
ORDER_TRANSITIONS = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP", "CANCELLED"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}


def can_transition(current_status: str, new_status: str) -> bool:
    return new_status in ORDER_TRANSITIONS.get(current_status, set())


def validate_transition(current_status: str, new_status: str):
    if not can_transition(current_status, new_status):
        raise ValueError(
            f"Invalid order transition: {current_status} -> {new_status}"
        )
