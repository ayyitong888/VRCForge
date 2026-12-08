"""Interrupt only an owned model request; leave turn and tool authority intact."""


class ProviderSteeredError(RuntimeError):
    code = "provider_steered"

    def __init__(self, owner):
        super().__init__("Provider request interrupted for pending user steering.")
        self.provider_usage = (
            dict(owner.response.usage or {}) if owner.response is not None
            else getattr(owner.error, "provider_usage", None)
        )


def interrupt_for_steer(owner, signals, *, enabled, join_seconds):
    if not enabled or signals.cancelled() or not signals.steer_pending():
        return
    owner.cancellation.set()
    # Do not release the owner or admit a replacement while its worker is alive.
    # Existing provider deadlines and user Stop remain authoritative.
    if owner.done.wait(join_seconds):
        raise ProviderSteeredError(owner)
