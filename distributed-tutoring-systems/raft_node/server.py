import json
import os
import random
import sqlite3
import threading
import time
import uuid
from concurrent import futures
from datetime import datetime, timezone
from typing import Dict, List, Optional

import grpc

import sys
sys.path.append('/app')
import authentication_pb2
import authentication_pb2_grpc
import availability_pb2
import availability_pb2_grpc
import logging_pb2
import logging_pb2_grpc
import notification_pb2
import notification_pb2_grpc
import raft_pb2
import raft_pb2_grpc


NODE_ID = os.getenv("NODE_ID", "raft1")
PORT = os.getenv("PORT", "60051")
PEERS = [p.strip() for p in os.getenv("PEERS", "").split(",") if p.strip()]
AUTH_ADDR = os.getenv("AUTH_ADDR", "auth:50051")
AVAIL_ADDR = os.getenv("AVAIL_ADDR", "avail:50052")
NOTIF_ADDR = os.getenv("NOTIF_ADDR", "notif:50056")
LOGGING_ADDR = os.getenv("LOGGING_HOST", "logging_service:50054")
APPT_DB_PATH = os.getenv("APPT_DB_PATH", "/data/appointments.db")
RAFT_STATE_DIR = os.getenv("RAFT_STATE_DIR", "/raftdata")

HEARTBEAT_INTERVAL = float(os.getenv("HEARTBEAT_INTERVAL", "1.0"))
ELECTION_TIMEOUT_MIN = float(os.getenv("ELECTION_TIMEOUT_MIN", "1.5"))
ELECTION_TIMEOUT_MAX = float(os.getenv("ELECTION_TIMEOUT_MAX", "3.0"))

ROLE_FOLLOWER = "FOLLOWER"
ROLE_CANDIDATE = "CANDIDATE"
ROLE_LEADER = "LEADER"
BOOK_OP = "BOOK_APPOINTMENT"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class BookingExecutor:
    def __init__(self):
        self.auth_stub = authentication_pb2_grpc.AuthenticatorStub(grpc.insecure_channel(AUTH_ADDR))
        self.avail_stub = availability_pb2_grpc.SetAvailabilityStub(grpc.insecure_channel(AVAIL_ADDR))
        self.notif_stub = notification_pb2_grpc.NotifierStub(grpc.insecure_channel(NOTIF_ADDR))
        self.log_stub = logging_pb2_grpc.LoggingServiceStub(grpc.insecure_channel(LOGGING_ADDR))
        self._init_db()

    def _db_connect(self):
        return sqlite3.connect(APPT_DB_PATH)

    def _init_db(self) -> None:
        os.makedirs(os.path.dirname(APPT_DB_PATH), exist_ok=True)
        conn = self._db_connect()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS appointments (
              appointment_id TEXT PRIMARY KEY,
              command_id TEXT UNIQUE,
              student_username TEXT NOT NULL,
              tutor_username TEXT NOT NULL,
              start_time TEXT NOT NULL,
              end_time TEXT NOT NULL,
              status TEXT NOT NULL,
              slot_id INTEGER NOT NULL
            );
            """
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(appointments)").fetchall()}
        if "command_id" not in cols:
            conn.execute("ALTER TABLE appointments ADD COLUMN command_id TEXT")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uniq_command_id ON appointments(command_id)")
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uniq_tutor_time_active
            ON appointments(tutor_username, start_time, end_time)
            WHERE status='BOOKED';
            """
        )
        conn.commit()
        conn.close()

    def _lookup_existing(self, command_id: str):
        conn = self._db_connect()
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM appointments WHERE command_id = ?",
            (command_id,),
        ).fetchone()
        conn.close()
        if row is None:
            return None
        return {
            "success": True,
            "appointment_id": row["appointment_id"],
            "student_username": row["student_username"],
            "tutor_username": row["tutor_username"],
            "start_time": row["start_time"],
            "end_time": row["end_time"],
            "status": row["status"],
            "slot_id": row["slot_id"],
            "message": "Appointment already committed earlier.",
        }

    def _log(self, appt_id: str, student_id: str, tutor_id: str, event_type: str, details: str) -> None:
        ts = now_iso()
        self.log_stub.LogEvent(logging_pb2.LogEventRequest(
            appointment_id=appt_id,
            actor_type="STUDENT",
            actor_id=student_id,
            event_type=event_type,
            details=details,
            timestamp=ts,
        ))
        self.log_stub.LogEvent(logging_pb2.LogEventRequest(
            appointment_id=appt_id,
            actor_type="TUTOR",
            actor_id=tutor_id,
            event_type=event_type,
            details=details,
            timestamp=ts,
        ))

    def apply_booking(self, entry: raft_pb2.LogEntry) -> dict:
        existing = self._lookup_existing(entry.command_id)
        if existing is not None:
            return existing

        token_resp = self.auth_stub.ValidateToken(authentication_pb2.ValidateTokenRequest(token=entry.token))
        if not token_resp.check:
            return {"success": False, "message": token_resp.message or "Invalid token."}
        if token_resp.role != authentication_pb2.STUDENT:
            return {"success": False, "message": "Only students can book appointments."}

        slot_reply = self.avail_stub.GetSlot(availability_pb2.GetSlotRequest(slot_id=entry.slot_id))
        if not slot_reply.check:
            return {"success": False, "message": slot_reply.message or "Timeslot does not exist."}
        time_slot = slot_reply.slot

        if entry.tutor_username != time_slot.tutor_username:
            return {
                "success": False,
                "message": f"That slot belongs to tutor '{time_slot.tutor_username}', not '{entry.tutor_username}'.",
            }

        tutor_resp = self.auth_stub.GetUser(authentication_pb2.GetUserRequest(username=time_slot.tutor_username))
        if not tutor_resp.check:
            return {"success": False, "message": tutor_resp.message or "Tutor does not exist."}

        book_resp = self.avail_stub.UpdateTimeSlotStatus(
            availability_pb2.UpdateTimeSlotStatusRequest(
                old_slot_id=-1,
                new_slot_id=entry.slot_id,
                is_booked="BOOKED"
            )
        )
        if not book_resp.check:
            return {"success": False, "message": book_resp.message or "Time slot already booked."}

        appointment_id = str(uuid.uuid4())
        conn = self._db_connect()
        try:
            conn.execute(
                """
                INSERT INTO appointments(command_id, appointment_id, student_username, tutor_username, start_time, end_time, status, slot_id)
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    entry.command_id,
                    appointment_id,
                    token_resp.username,
                    entry.tutor_username,
                    time_slot.start_time,
                    time_slot.end_time,
                    "BOOKED",
                    time_slot.id,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            conn.close()
            existing = self._lookup_existing(entry.command_id)
            if existing is not None:
                return existing
            return {"success": False, "message": "Appointment insert failed due to duplicate booking."}
        conn.close()

        details = f"Raft committed booking for slot {time_slot.id} ({time_slot.start_time} - {time_slot.end_time})"
        try:
            self._log(appointment_id, token_resp.username, entry.tutor_username, "BOOKED", details)
        except Exception as exc:
            print(f"[{NODE_ID}] logging side effect failed: {exc}", flush=True)

        try:
            self.notif_stub.SendBookingConfirmation(notification_pb2.SendBookingConfirmationRequest(
                user_email=token_resp.email,
                tutor_email=tutor_resp.email,
                user_username=token_resp.username,
                tutor_username=entry.tutor_username,
                start_time=time_slot.start_time,
                end_time=time_slot.end_time,
                appointment_id=appointment_id,
            ))
        except Exception as exc:
            print(f"[{NODE_ID}] notification side effect failed: {exc}", flush=True)

        return {
            "success": True,
            "appointment_id": appointment_id,
            "student_username": token_resp.username,
            "tutor_username": entry.tutor_username,
            "start_time": time_slot.start_time,
            "end_time": time_slot.end_time,
            "status": "BOOKED",
            "slot_id": time_slot.id,
            "message": "Appointment committed through Raft.",
        }


class RaftNode(raft_pb2_grpc.RaftNodeServiceServicer):
    def __init__(self):
        self.node_id = NODE_ID
        self.port = PORT
        self.peers: Dict[str, str] = {}
        for peer in PEERS:
            if ":" not in peer:
                continue
            host, peer_port = peer.split(":", 1)
            self.peers[host] = f"{host}:{peer_port}"

        self.state_path = os.path.join(RAFT_STATE_DIR, f"{self.node_id}_state.json")
        os.makedirs(RAFT_STATE_DIR, exist_ok=True)

        self.lock = threading.RLock()
        self.executor = BookingExecutor()

        self.current_term = 0
        self.voted_for: Optional[str] = None
        self.role = ROLE_FOLLOWER
        self.leader_id = ""
        self.log: List[raft_pb2.LogEntry] = []
        self.commit_index = -1
        self.last_applied = -1
        self.command_results = {}
        self.last_heartbeat = time.time()
        self.election_deadline = self._next_election_deadline()

        self._load_state()

        self.stop_event = threading.Event()
        threading.Thread(target=self._election_loop, daemon=True).start()
        threading.Thread(target=self._heartbeat_loop, daemon=True).start()

    def _next_election_deadline(self):
        return time.time() + random.uniform(ELECTION_TIMEOUT_MIN, ELECTION_TIMEOUT_MAX)

    def _save_state(self):
        payload = {
            "current_term": self.current_term,
            "voted_for": self.voted_for,
            "leader_id": self.leader_id,
            "commit_index": self.commit_index,
            "last_applied": self.last_applied,
            "log": [
                {
                    "term": e.term,
                    "index": e.index,
                    "command_id": e.command_id,
                    "operation": e.operation,
                    "token": e.token,
                    "slot_id": e.slot_id,
                    "tutor_username": e.tutor_username,
                }
                for e in self.log
            ],
        }
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)

    def _load_state(self):
        if not os.path.exists(self.state_path):
            return
        with open(self.state_path, "r", encoding="utf-8") as f:
            payload = json.load(f)

        self.current_term = int(payload.get("current_term", 0))
        self.voted_for = payload.get("voted_for")
        self.role = ROLE_FOLLOWER
        self.leader_id = payload.get("leader_id", "")
        self.commit_index = int(payload.get("commit_index", -1))
        self.last_applied = int(payload.get("last_applied", -1))
        self.log = [raft_pb2.LogEntry(**entry) for entry in payload.get("log", [])]
        self.election_deadline = self._next_election_deadline()
        self.last_heartbeat = time.time()

    def _majority(self):
        return (len(self.peers) + 1) // 2 + 1

    def _become_follower(self, new_term=None, leader_id=""):
        with self.lock:
            if new_term is not None and new_term > self.current_term:
                self.current_term = new_term
                self.voted_for = None
            self.role = ROLE_FOLLOWER
            self.leader_id = leader_id
            self.last_heartbeat = time.time()
            self.election_deadline = self._next_election_deadline()
            self._save_state()

    def _peer_stub(self, peer_addr):
        return raft_pb2_grpc.RaftNodeServiceStub(grpc.insecure_channel(peer_addr))

    def _election_loop(self):
        while not self.stop_event.is_set():
            time.sleep(0.05)
            with self.lock:
                should_start = self.role != ROLE_LEADER and time.time() >= self.election_deadline
            if not should_start:
                continue

            with self.lock:
                self.role = ROLE_CANDIDATE
                self.current_term += 1
                term = self.current_term
                self.voted_for = self.node_id
                self.leader_id = ""
                self.election_deadline = self._next_election_deadline()
                self._save_state()
                print(f"[{self.node_id}] election timeout -> CANDIDATE for term {term}", flush=True)

            votes = 1
            for peer_id, peer_addr in self.peers.items():
                try:
                    print(f"Node {self.node_id} sends RPC RequestVote to Node {peer_id}", flush=True)
                    reply = self._peer_stub(peer_addr).RequestVote(
                        raft_pb2.RequestVoteRequest(term=term, candidate_id=self.node_id),
                        timeout=1.0
                    )
                    if reply.term > term:
                        self._become_follower(reply.term, "")
                        votes = 0
                        break
                    if reply.vote_granted:
                        votes += 1
                except Exception as exc:
                    print(f"[{self.node_id}] RequestVote to {peer_id} failed: {exc}", flush=True)

            with self.lock:
                if self.role != ROLE_CANDIDATE or self.current_term != term:
                    continue
                if votes >= self._majority():
                    self.role = ROLE_LEADER
                    self.leader_id = self.node_id
                    self.last_heartbeat = time.time()
                    self._save_state()
                    print(f"[{self.node_id}] becomes LEADER for term {term}", flush=True)
                else:
                    self.role = ROLE_FOLLOWER
                    self.voted_for = None
                    self.election_deadline = self._next_election_deadline()
                    self._save_state()
                    print(f"[{self.node_id}] election term {term} lost with {votes} vote(s)", flush=True)

    def _heartbeat_loop(self):
        while not self.stop_event.is_set():
            time.sleep(HEARTBEAT_INTERVAL)
            with self.lock:
                if self.role != ROLE_LEADER:
                    continue
                term = self.current_term
                commit_index = self.commit_index
                current_log = list(self.log)
            self._replicate_log(term, current_log, commit_index)

    def _replicate_log(self, term, log_snapshot, commit_index):
        ack_count = 1
        for peer_id, peer_addr in self.peers.items():
            try:
                print(f"Node {self.node_id} sends RPC AppendEntries to Node {peer_id}", flush=True)
                reply = self._peer_stub(peer_addr).AppendEntries(
                    raft_pb2.AppendEntriesRequest(
                        term=term,
                        leader_id=self.node_id,
                        full_log=log_snapshot,
                        commit_index=commit_index,
                    ),
                    timeout=1.5,
                )
                if reply.term > term:
                    self._become_follower(reply.term, "")
                    return ack_count
                if reply.success:
                    ack_count += 1
            except Exception as exc:
                print(f"[{self.node_id}] AppendEntries to {peer_id} failed: {exc}", flush=True)
        return ack_count

    def _apply_committed_entries(self):
        while True:
            with self.lock:
                if self.last_applied >= self.commit_index or self.last_applied + 1 >= len(self.log):
                    self._save_state()
                    return
                next_index = self.last_applied + 1
                entry = self.log[next_index]
                leader_mode = self.role == ROLE_LEADER

            if leader_mode and entry.operation == BOOK_OP:
                result = self.executor.apply_booking(entry)
            else:
                result = {
                    "success": True,
                    "message": f"Node {self.node_id} marked committed log index {entry.index}.",
                    "slot_id": entry.slot_id,
                    "tutor_username": entry.tutor_username,
                }

            with self.lock:
                self.command_results[entry.command_id] = result
                self.last_applied = next_index
                self._save_state()

    def RequestVote(self, request, context):
        print(f"Node {self.node_id} runs RPC RequestVote called by Node {request.candidate_id}", flush=True)
        with self.lock:
            if request.term < self.current_term:
                return raft_pb2.RequestVoteReply(
                    term=self.current_term,
                    vote_granted=False,
                    node_id=self.node_id
                )

            if request.term > self.current_term:
                self.current_term = request.term
                self.voted_for = None
                self.role = ROLE_FOLLOWER
                self.leader_id = ""

            granted = False
            if self.voted_for in (None, request.candidate_id):
                self.voted_for = request.candidate_id
                self.role = ROLE_FOLLOWER
                self.last_heartbeat = time.time()
                self.election_deadline = self._next_election_deadline()
                granted = True

            self._save_state()
            return raft_pb2.RequestVoteReply(
                term=self.current_term,
                vote_granted=granted,
                node_id=self.node_id
            )

    def AppendEntries(self, request, context):
        print(f"Node {self.node_id} runs RPC AppendEntries called by Node {request.leader_id}", flush=True)
        with self.lock:
            if request.term < self.current_term:
                return raft_pb2.AppendEntriesReply(
                    term=self.current_term,
                    success=False,
                    node_id=self.node_id
                )

            if request.term >= self.current_term:
                self.current_term = request.term
                self.role = ROLE_FOLLOWER
                self.leader_id = request.leader_id
                self.voted_for = None
                self.last_heartbeat = time.time()
                self.election_deadline = self._next_election_deadline()
                self.log = [raft_pb2.LogEntry(
                    term=e.term,
                    index=e.index,
                    command_id=e.command_id,
                    operation=e.operation,
                    token=e.token,
                    slot_id=e.slot_id,
                    tutor_username=e.tutor_username,
                ) for e in request.full_log]
                self.commit_index = min(request.commit_index, len(self.log) - 1)
                self._save_state()

        self._apply_committed_entries()
        return raft_pb2.AppendEntriesReply(
            term=self.current_term,
            success=True,
            node_id=self.node_id
        )

    def ClientCommand(self, request, context):
        caller = request.client_id or "client"
        print(f"Node {self.node_id} runs RPC ClientCommand called by Node {caller}", flush=True)
        with self.lock:
            current_role = self.role
            leader_id = self.leader_id

        if current_role != ROLE_LEADER:
            if leader_id and leader_id in self.peers:
                try:
                    print(f"Node {self.node_id} sends RPC ClientCommand to Node {leader_id}", flush=True)
                    forward_req = raft_pb2.ClientCommandRequest(
                        client_id=self.node_id,
                        command_id=request.command_id,
                        operation=request.operation,
                        token=request.token,
                        slot_id=request.slot_id,
                        tutor_username=request.tutor_username,
                        forwarded=True,
                    )
                    return self._peer_stub(self.peers[leader_id]).ClientCommand(forward_req, timeout=5.0)
                except Exception as exc:
                    return raft_pb2.ClientCommandReply(
                        success=False,
                        leader_id=leader_id,
                        message=f"Forwarding to leader failed: {exc}",
                    )
            return raft_pb2.ClientCommandReply(
                success=False,
                leader_id=leader_id,
                message="Leader unknown. Retry shortly."
            )

        command_id = request.command_id or str(uuid.uuid4())
        with self.lock:
            if command_id in self.command_results:
                cached = self.command_results[command_id]
                return raft_pb2.ClientCommandReply(
                    success=cached.get("success", False),
                    leader_id=self.node_id,
                    message=cached.get("message", ""),
                    appointment_id=cached.get("appointment_id", ""),
                    student_username=cached.get("student_username", ""),
                    tutor_username=cached.get("tutor_username", request.tutor_username),
                    start_time=cached.get("start_time", ""),
                    end_time=cached.get("end_time", ""),
                    status=cached.get("status", ""),
                    slot_id=cached.get("slot_id", request.slot_id),
                )

            entry = raft_pb2.LogEntry(
                term=self.current_term,
                index=len(self.log),
                command_id=command_id,
                operation=request.operation,
                token=request.token,
                slot_id=request.slot_id,
                tutor_username=request.tutor_username,
            )
            self.log.append(entry)
            self._save_state()
            term = self.current_term
            log_snapshot = list(self.log)

        ack_count = self._replicate_log(term, log_snapshot, self.commit_index)
        if ack_count < self._majority():
            return raft_pb2.ClientCommandReply(
                success=False,
                leader_id=self.node_id,
                message=f"Command replicated to {ack_count} node(s), below majority {self._majority()}.",
            )

        with self.lock:
            self.commit_index = entry.index
            self._save_state()
            log_snapshot = list(self.log)
            commit_index = self.commit_index

        self._replicate_log(term, log_snapshot, commit_index)
        self._apply_committed_entries()

        with self.lock:
            result = self.command_results.get(
                command_id,
                {"success": False, "message": "Committed but no result found."}
            )

        return raft_pb2.ClientCommandReply(
            success=result.get("success", False),
            leader_id=self.node_id,
            message=result.get("message", ""),
            appointment_id=result.get("appointment_id", ""),
            student_username=result.get("student_username", ""),
            tutor_username=result.get("tutor_username", request.tutor_username),
            start_time=result.get("start_time", ""),
            end_time=result.get("end_time", ""),
            status=result.get("status", ""),
            slot_id=result.get("slot_id", request.slot_id),
        )


def serve() -> None:
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=20))
    raft_pb2_grpc.add_RaftNodeServiceServicer_to_server(RaftNode(), server)
    server.add_insecure_port(f"[::]:{PORT}")
    server.start()
    print(f"Raft node {NODE_ID} listening on port {PORT}", flush=True)
    server.wait_for_termination()


if __name__ == "__main__":
    serve()