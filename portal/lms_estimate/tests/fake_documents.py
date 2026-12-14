"""A strict stand in for a Firestore collection (round 328), for the
DocumentStore checks. Full paths, copies in and out, create refuses an
existing document, and a written document is checked the way Firestore
checks one: string map keys, no arrays inside arrays, under 1 MiB.

Round 731 (review C723-1): every write stamps the document with a new update
time, read back as the snapshot's `update_time`. `update` and `delete` take
Firestore's last update time precondition (`option`, as the document's client
makes it with `write_option(last_update_time=...)`, like Firestore's client, or
the dict the store passes for a document without a client) and refuse with
FailedPrecondition when the document changed or is gone. A write that changes
nothing keeps the old update time, as Firestore's does.

Round 837 (review C829-1): a query can also take `where(field, "==", value)`
(a document without the field is left out, as Firestore leaves it out),
`order_by("__name__")` (document id order, Firestore's FieldPath.document_id())
and `start_after(snapshot)` (only after an order, like Firestore's cursor). Each
stream is also noted in `db.queries` with its filters, order, cursor and limit,
and `db.streamed` counts the documents all streams returned (each query's own
count is its `returned`)."""
import copy
import json


class AlreadyExists(Exception):
    pass


class Unavailable(Exception):
    pass


class FailedPrecondition(Exception):
    pass


class NotFound(Exception):
    pass


def _stamp_of(option):
    if isinstance(option, dict):
        return option.get("last_update_time")
    return getattr(option, "_last_update_time", None)


def _firestore_shape(v, in_array=False):
    if isinstance(v, dict):
        return all(isinstance(k, str) and k and _firestore_shape(x) for k, x in v.items())
    if isinstance(v, list):
        return not in_array and all(_firestore_shape(x, True) for x in v)
    return v is None or isinstance(v, (str, int, float, bool))


class Snap:
    def __init__(self, id, data, update_time=None):
        self.id, self._d = id, data
        self.exists = data is not None
        self.update_time = update_time if self.exists else None

    def to_dict(self):
        return copy.deepcopy(self._d) if self._d is not None else None


class LastUpdate:
    """What the fake client's write_option makes (Firestore's is a LastUpdateOption)."""

    def __init__(self, stamp):
        self._last_update_time = stamp


class Doc:
    def __init__(self, db, path):
        self.db, self.path, self.id = db, path, path.rsplit("/", 1)[-1]
        self._client = db

    def _fail(self, op):
        if self.db.fail and self.db.fail(op, self.path):
            raise Unavailable(op)

    def _check(self, data):
        if not _firestore_shape(data):
            raise ValueError("Firestore would refuse this document's shape")
        if len(json.dumps(data).encode("utf-8")) > 1_048_576:
            raise ValueError("Firestore would refuse a document over 1 MiB")

    def get(self):
        self._fail("get")
        self.db.calls.append(("get", self.path))
        if self.db.before_get:
            self.db.before_get(self.path)
        snap = Snap(self.id, copy.deepcopy(self.db.docs.get(self.path)), self.db.stamp(self.path))
        if self.db.after_get:
            self.db.after_get(self.path)
        return snap

    def _hook(self, op):
        if self.db.before_write:
            self.db.before_write(op, self.path)

    def _held(self, option):
        if option is None:
            return
        if self.path not in self.db.docs or _stamp_of(option) != self.db.stamp(self.path):
            raise FailedPrecondition(self.path)

    def _put(self, data):
        if self.db.docs.get(self.path) != data or self.path not in self.db.docs:
            self.db.tick += 1
            self.db.times[self.path] = self.db.tick
        self.db.docs[self.path] = copy.deepcopy(data)

    def create(self, data):
        self._hook("create")
        self._fail("create")
        self._check(data)
        if self.path in self.db.docs:
            raise AlreadyExists(self.path)
        self._put(data)

    def set(self, data):
        self._hook("set")
        self._fail("set")
        self._check(data)
        self._put(data)

    def update(self, fields, option=None):
        self._hook("update")
        self._fail("update")
        if self.path not in self.db.docs:
            raise (FailedPrecondition if option is not None else NotFound)(self.path)
        self._held(option)
        merged = dict(copy.deepcopy(self.db.docs[self.path]), **copy.deepcopy(fields))
        self._check(merged)
        self._put(merged)

    def delete(self, option=None):
        """Firestore's removes one document only (and nothing under it)."""
        self._hook("delete")
        self._fail("delete")
        self._held(option)
        self.db.calls.append(("delete", self.path))
        self.db.docs.pop(self.path, None)
        self.db.times.pop(self.path, None)

    def collection(self, name):
        return Col(self.db, self.path + "/" + name)


class Col:
    def __init__(self, db, path, order=None, n=None, where=(), after=None):
        self.db, self.path, self._order, self._n = db, path, order, n
        self._where, self._after = tuple(where), after

    def _copy(self, **kw):
        a = dict(order=self._order, n=self._n, where=self._where, after=self._after)
        a.update(kw)
        return Col(self.db, self.path, **a)

    def document(self, id):
        assert isinstance(id, str) and "/" not in id and id, id
        return Doc(self.db, self.path + "/" + id)

    def where(self, field, op, value):
        assert op == "==", op
        return self._copy(where=self._where + ((field, value),))

    def order_by(self, field, direction="ASCENDING"):
        assert direction in ("ASCENDING", "DESCENDING")
        return self._copy(order=(field, direction))

    def start_after(self, snap):
        assert self._order is not None, "Firestore's cursor here follows an order"
        assert isinstance(snap, Snap), snap
        return self._copy(after=snap)

    def limit(self, n):
        return self._copy(n=n)

    def stream(self):
        if self.db.fail and self.db.fail("stream", self.path):
            raise Unavailable("stream")
        self.db.calls.append(("stream", self.path, self._order, self._n))
        self.db.queries.append({"path": self.path, "where": self._where, "order": self._order,
                                "after": self._after.id if self._after is not None else None, "limit": self._n})
        depth = self.path.count("/") + 1
        rows = [(p, d) for p, d in self.db.docs.items()
                if p.startswith(self.path + "/") and p.count("/") == depth]
        for f, value in self._where:
            rows = [r for r in rows if f in r[1] and r[1][f] == value and type(r[1][f]) is type(value)]
        if self._order:
            f, direction = self._order
            if f == "__name__":
                key = lambda r: r[0].rsplit("/", 1)[-1]  # noqa: E731
            else:
                rows = [r for r in rows if f in r[1]]   # Firestore leaves out documents without the field
                key = lambda r: r[1][f]  # noqa: E731
            rows.sort(key=key, reverse=direction == "DESCENDING")
            if self._after is not None:
                mark = self._after.id if f == "__name__" else self._after.to_dict().get(f)
                rows = [r for r in rows if (key(r) < mark if direction == "DESCENDING" else key(r) > mark)]
        if self._n is not None:
            rows = rows[:self._n]
        self.db.streamed += len(rows)
        self.db.queries[-1]["returned"] = len(rows)
        return [Snap(p.rsplit("/", 1)[-1], copy.deepcopy(d), self.db.stamp(p)) for p, d in rows]


class DB:
    def __init__(self):
        self.docs, self.calls, self.fail = {}, [], None
        self.queries = []   # round 837: every stream's filters, order, cursor and limit
        self.streamed = 0   # round 837 (R837-1): documents every stream has returned, in all
        # Round 731: update times, and hooks a test uses to run a rival call at an exact point.
        self.times, self.tick = {}, 0
        self.before_write = None   # before_write(op, path) runs before each create, set, update or delete
        self.before_get = None     # before_get(path) runs before each get answers
        self.after_get = None      # after_get(path) runs after a get read, before it answers

    @staticmethod
    def write_option(last_update_time):
        return LastUpdate(last_update_time)

    def stamp(self, path):
        """The document's update time (a document a test put in directly has time 0)."""
        if path not in self.docs:
            return None
        return self.times.get(path, 0)

    def collection(self, name):
        return Col(self, name)
