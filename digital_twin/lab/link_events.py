import socket
import threading
from contextlib import contextmanager


class LinkEvents:
    def __init__(self, epoch):
        self.epoch = epoch
        self.seq = 0
        self.changed = threading.Condition()
        self.done = threading.Event()
        self.slots = threading.BoundedSemaphore(4)

    def read(self, version):
        if not self.slots.acquire(False):
            raise ValueError('listener_budget')
        try:
            with self.changed:
                self.changed.wait_for(lambda: self.done.is_set() or version != self.version(), 5)
                return {'version': self.version()}
        finally:
            self.slots.release()

    def version(self):
        return f'{self.epoch}-{self.seq}'

    def listen(self):
        try:
            with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as sock:
                sock.bind((0, 1))
                sock.settimeout(0.5)
                while not self.done.is_set():
                    try:
                        sock.recv(65536)
                    except socket.timeout:
                        continue
                    with self.changed:
                        self.seq += 1
                        self.changed.notify_all()
        except (OSError, AttributeError):
            return


@contextmanager
def link_events(epoch):
    events = LinkEvents(epoch)
    thread = threading.Thread(target=events.listen, daemon=True)
    thread.start()
    try:
        yield events
    finally:
        with events.changed:
            events.done.set()
            events.changed.notify_all()
        thread.join(1)
