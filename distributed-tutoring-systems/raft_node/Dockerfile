FROM python:3.10-slim
WORKDIR /app

COPY raft_node/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY raft_node/ ./raft_node
COPY protos /protos

RUN python -m grpc_tools.protoc -I/protos \
  --python_out=/app --grpc_python_out=/app /protos/raft.proto && \
  python -m grpc_tools.protoc -I/protos \
  --python_out=/app --grpc_python_out=/app /protos/authentication.proto && \
  python -m grpc_tools.protoc -I/protos \
  --python_out=/app --grpc_python_out=/app /protos/availability.proto && \
  python -m grpc_tools.protoc -I/protos \
  --python_out=/app --grpc_python_out=/app /protos/logging.proto && \
  python -m grpc_tools.protoc -I/protos \
  --python_out=/app --grpc_python_out=/app /protos/notification.proto && \
  python -m grpc_tools.protoc -I/protos \
  --python_out=/app --grpc_python_out=/app /protos/create.proto

EXPOSE 60051 60052 60053 60054 60055
CMD ["python", "raft_node/server.py"]