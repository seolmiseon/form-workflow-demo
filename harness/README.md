# Central workflow loop
This source snapshot contains the workflow manager, queue, role routing, collector,
continuation and recovery logic, and their tests. Start with runtime/workflow.py,
runtime/manager.py, runtime/peer_collector.py and runtime/workflow_continuation.py.
Production role bindings, runtime state, and one-off operational repair scripts
are excluded. This snapshot is for architecture review.
