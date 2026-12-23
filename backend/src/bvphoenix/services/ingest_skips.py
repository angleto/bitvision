"""Why a file of an upload was left out.

The interface says it in the reader's language, so it needs a value to look up:
the free ``reason`` beside it is English, carries exception text, and is for the
log and for whoever investigates.
"""

from enum import StrEnum


class SkipCode(StrEnum):
    ALREADY_HERE = "already_here"
    #: The uploader's copy of the study sits in a record this upload may not touch.
    IN_ANOTHER_RECORD = "in_another_record"
    NOT_SUPPORTED = "not_supported"
    #: Viewer programs and autorun files that hospital discs carry.
    DISC_PROGRAM = "disc_program"
    EMPTY = "empty"
    TOO_LARGE = "too_large"
    DAMAGED = "damaged"
    #: The bytes could not be moved or stored: trying again may work.
    TRANSFER_FAILED = "transfer_failed"
    #: A document needs a health record to go into, and none was named.
    NEEDS_RECORD = "needs_record"
