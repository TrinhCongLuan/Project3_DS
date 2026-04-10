"""
Create Appointment Service (gRPC)
---------------------------------
This service becomes the business-facing entry point for booking requests.
Instead of directly committing the booking locally, it forwards the request to
an internal 5-node Raft cluster. The current Raft leader commits the command,
replicates it, and performs the booking side effects.
"""

import os
import uuid
from concurrent import futures

import grpc

import create_pb2
import create_pb2_grpc
import raft_pb2
import raft_pb2_grpc


RAFT_ENTRY_ADDR = os.getenv("RAFT_ENTRY_ADDR", "raft1:60051")
THIS_NODE_ID = os.getenv("CREATE_NODE_ID", "create_service")


class CreateSvc(create_pb2_grpc.CreateAppointmentServiceServicer):
    def __init__(self):
        self.raft_stub = raft_pb2_grpc.RaftNodeServiceStub(grpc.insecure_channel(RAFT_ENTRY_ADDR))

    def CreateAppointment(self, request, context):
        command_id = str(uuid.uuid4())
        try:
            reply = self.raft_stub.ClientCommand(
                raft_pb2.ClientCommandRequest(
                    client_id=THIS_NODE_ID,
                    command_id=command_id,
                    operation="BOOK_APPOINTMENT",
                    token=request.token,
                    slot_id=request.slot_id,
                    tutor_username=request.tutor_username,
                ),
                timeout=8.0,
            )
        except grpc.RpcError as exc:
            return create_pb2.AppointmentResponse(
                appointment_id="",
                status="",
                message=f"Raft cluster unavailable: {exc.details() or str(exc)}",
            )

        if not reply.success:
            return create_pb2.AppointmentResponse(
                appointment_id="",
                status="",
                message=reply.message or "Booking was not committed by Raft.",
            )

        return create_pb2.AppointmentResponse(
            appointment_id=reply.appointment_id,
            student_username=reply.student_username,
            tutor_username=reply.tutor_username,
            start_time=reply.start_time,
            end_time=reply.end_time,
            status=reply.status,
            slot_id=reply.slot_id,
            message=reply.message,
        )


def serve() -> None:
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=10))
    create_pb2_grpc.add_CreateAppointmentServiceServicer_to_server(CreateSvc(), server)
    server.add_insecure_port("[::]:50053")
    server.start()
    print(f"CreateAppointmentService is running on port 50053 and forwarding bookings to {RAFT_ENTRY_ADDR}.", flush=True)
    server.wait_for_termination()


if __name__ == "__main__":
    serve()