"""Exact partial CoreAudio acquisition and failed setup cleanup evidence."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PartialTapAllocation:
    """Acquired IDs, with separate proof for each dependency release."""

    tap_id: int
    tap_uuid: str
    mic_uid: str
    aggregate_id: int | None = None
    aggregate_uid: str | None = None
    aggregate_name: str | None = None
    aggregate_released: bool = False
    tap_released: bool = False


class PartialTapAllocationError(RuntimeError):
    """A setup failure whose acquired allocation could not be proven closed."""

    def __init__(self, allocation, setup_error, cleanup_error) -> None:
        self.allocation: PartialTapAllocation = allocation
        self.setup_error: Exception = setup_error
        self.cleanup_error: Exception = cleanup_error
        super().__init__(
            f"Partial mic+tap allocation retained: setup: {setup_error}; "
            f"cleanup: {cleanup_error}"
        )


def close_failed_allocation(allocation, setup_error, coreaudio) -> None:
    """Attempt cleanup once; dependent tap release requires aggregate proof.

    Raises:
        PartialTapAllocationError: Either owned resource release is unproven.
    """
    try:
        if allocation.aggregate_id is not None:
            from scarecrow._coreaudio import destroy_aggregate_device

            if not destroy_aggregate_device(allocation.aggregate_id):
                raise RuntimeError(
                    "Partial aggregate destruction failed; dependent tap "
                    "destruction was not attempted"
                )
        allocation.aggregate_released = True
        status = coreaudio.AudioHardwareDestroyProcessTap(allocation.tap_id)
        if status != 0:
            raise RuntimeError(f"Partial tap destruction failed (OSStatus={status})")
        allocation.tap_released = True
    except Exception as cleanup_error:
        raise PartialTapAllocationError(
            allocation, setup_error, cleanup_error
        ) from setup_error
