"""Small, strict Firestore compare-and-set primitive shared by critical writes.

No read/check/set fallback: stores without update-time preconditions fail
closed. Test stores implement the same precondition contract.

Round 127 amendment (Codex's round 126 counter): the Firestore option class is
imported when a write needs it, never when the module loads. Every portal
module must import without the Google client library (rounds 116 and 117: the
Mac's `make ship` runs a suite that stubs `google` as a plain module, and a
module level `from google.cloud...` import failed the whole ship there).
Where the library cannot be imported, the precondition travels as a dict,
which the test stores accept and the real client would refuse, so a real
write can never go out unconditioned.
"""
import copy


class Busy(RuntimeError):
    pass


def conflict(exc):
    return type(exc).__name__ in ('AlreadyExists', 'Conflict', 'FailedPrecondition', 'Aborted', 'Exists')


def _precondition(stamp):
    try:
        from google.cloud.firestore_v1 import LastUpdateOption
    except Exception:  # noqa: BLE001 - the library is not loadable here (tests only)
        # Not only ImportError: with the libraries installed and `google`
        # stubbed as a plain module (the Mac's suite), the import machinery
        # raises AttributeError ("module 'google' has no attribute
        # '__path__'"). Round 127's own test found it.
        return {'last_update_time': stamp}
    return LastUpdateOption(stamp)


def write(ref, snap, body):
    if not snap.exists:
        return ref.create(body)
    stamp = getattr(snap, 'update_time', None)
    if stamp is None:
        raise RuntimeError('Store does not support conditional writes')
    return ref.update(body, option=_precondition(stamp))


def delete_if(ref, keep, *, tries=8):
    """Round 130: delete the document only as it was read. keep(current or
    None) -> a reason to keep it, or "" to delete. Returns the reason, or ""
    when it was deleted (or was already gone)."""
    for _ in range(tries):
        snap = ref.get()
        held = copy.deepcopy(snap.to_dict()) if snap.exists else None
        if held is None:
            return ""
        why = keep(held)
        if why:
            return why
        stamp = getattr(snap, 'update_time', None)
        if stamp is None:
            raise RuntimeError('Store does not support conditional writes')
        try:
            ref.delete(option=_precondition(stamp))
            return ""
        except Exception as exc:
            if not conflict(exc):
                raise
    raise Busy('Record kept changing; retry the operation')


def change(ref, update, *, tries=8):
    """update(current or None) -> (new body or None, return value).

    The callback can be repeated after a conflict, so it must have no
    external side effects. None leaves the document unchanged.
    """
    for _ in range(tries):
        snap = ref.get()
        held = copy.deepcopy(snap.to_dict()) if snap.exists else None
        body, result = update(held)
        if body is None:
            return result
        try:
            write(ref, snap, body)
            return result
        except Exception as exc:
            if not conflict(exc):
                raise
    raise Busy('Record kept changing; retry the operation')
