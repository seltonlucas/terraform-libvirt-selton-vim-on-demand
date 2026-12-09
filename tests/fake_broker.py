"""A minimal MQTT 5.0 broker on a loopback port, for the tests of odim_mqtt and odim_events.

It answers what a client sends, routes PUBLISH to matching subscriptions and records everything; it is not a broker to run.
It builds its packets with its own small encoders, so a mistake in odim_mqtt cannot hide in both ends. Failures the tests need are
plain attributes: refuse the connection, require credentials, stay silent, refuse a subscription, never acknowledge, drop the sockets.
"""
import socket
import threading
import time


def varint(number):
    out = bytearray()
    while True:
        byte, number = number % 128, number // 128
        out.append(byte | 0x80 if number else byte)
        if not number:
            return bytes(out)


def text(value):
    raw = value.encode("utf-8")
    return len(raw).to_bytes(2, "big") + raw


def matches(topic_filter, topic):
    levels, parts = topic_filter.split("/"), topic.split("/")
    for index, level in enumerate(levels):
        if level == "#":
            return True
        if index >= len(parts) or (level != "+" and level != parts[index]):
            return False
    return len(levels) == len(parts)


def recv_exact(sock, count):
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            if data:
                raise ConnectionError("cut short")
            return None
        data += chunk
    return data


def read_packet(sock):
    first = recv_exact(sock, 1)
    if first is None:
        return None
    length, shift = 0, 0
    while True:
        byte = recv_exact(sock, 1)[0]
        length += (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            break
    return first[0], (recv_exact(sock, length) if length else b"")


class Connection:
    def __init__(self, sock):
        self.sock, self.lock, self.filters, self.next_id = sock, threading.Lock(), [], 0

    def send(self, raw):
        with self.lock:
            self.sock.sendall(raw)


class FakeBroker:
    def __init__(self, testcase):
        self.users = None            # {(user name, password)} when set, anything else is refused with 0x86
        self.connack = 0             # reason code of the CONNACK
        self.reply_to_connect = None  # raw bytes sent instead of the CONNACK
        self.suback_code = None      # reason code of the SUBACK instead of the granted QoS
        self.puback_code = 0
        self.ack_publishes = True
        self.silent = False          # no PINGRESP
        self.connects, self.subscriptions, self.published = [], [], []
        self.acked, self.pings, self.disconnects = [], 0, 0
        self.connections, self.lock = [], threading.Lock()
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        testcase.addCleanup(self.close)
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            connection = Connection(sock)
            with self.lock:
                self.connections.append(connection)
            threading.Thread(target=self.serve, args=(connection,), daemon=True).start()

    def close(self):
        self.drop()
        self.listener.close()

    def drop(self):
        with self.lock:
            connections, self.connections = self.connections, []
        for connection in connections:
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.sock.close()

    def wait_for(self, predicate, timeout=2.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.005)
        return bool(predicate())

    def send_raw(self, raw):
        for connection in list(self.connections):
            connection.send(raw)

    def inject(self, topic, payload, qos=1, retain=False):
        """Deliver a message as if another client had published it."""
        for connection in list(self.connections):
            for topic_filter, options in connection.filters:
                if matches(topic_filter, topic):
                    granted = min(qos, options & 3) if qos < 2 else qos
                    first = 0x30 | granted << 1 | (1 if retain else 0)
                    connection.next_id += 1
                    body = text(topic) + (connection.next_id.to_bytes(2, "big") if granted else b"") + b"\x00" + payload
                    connection.send(bytes([first]) + varint(len(body)) + body)
                    break

    def serve(self, connection):
        sock = connection.sock
        try:
            packet = read_packet(sock)
            if packet is None or packet[0] >> 4 != 1:
                return
            body = packet[1]
            size = int.from_bytes(body[:2], "big")
            name, level, flags = body[2:2 + size], body[2 + size], body[3 + size]
            keepalive, index = int.from_bytes(body[4 + size:6 + size], "big"), 6 + size
            while body[index] & 0x80:       # the properties: a variable byte length, then that many bytes
                index += 1
            index += 1 + body[index]
            fields = []
            for present in (True, bool(flags & 0x80), bool(flags & 0x40)):
                if present:
                    length = int.from_bytes(body[index:index + 2], "big")
                    fields.append(body[index + 2:index + 2 + length])
                    index += 2 + length
                else:
                    fields.append(None)
            user = fields[1].decode() if fields[1] is not None else None
            password = fields[2].decode() if fields[2] is not None else None
            connection.client_id = fields[0].decode()
            self.connects.append({"client_id": connection.client_id, "username": user, "password": password, "keepalive": keepalive, "flags": flags, "level": level, "name": name})
            reason = self.connack
            if name != b"MQTT" or level != 5:
                reason = 0x84
            elif self.users is not None and (user, password) not in self.users:
                reason = 0x86
            if self.reply_to_connect is not None:
                connection.send(self.reply_to_connect)
                return
            connection.send(b"\x20\x03\x00" + bytes([reason]) + b"\x00")
            if reason:
                return
            while True:
                packet = read_packet(sock)
                if packet is None:
                    return
                kind, body = packet[0] >> 4, packet[1]
                if kind == 8:
                    self.subscribe(connection, body)
                elif kind == 3:
                    self.publish(connection, packet[0] & 0xF, body)
                elif kind == 4:
                    self.acked.append(int.from_bytes(body[:2], "big"))
                elif kind == 12:
                    self.pings += 1
                    if not self.silent:
                        connection.send(b"\xd0\x00")
                elif kind == 14:
                    self.disconnects += 1
                    return
        except (OSError, ConnectionError, IndexError):
            return

    def subscribe(self, connection, body):
        packet_id, index = body[:2], 2
        while body[index] & 0x80:
            index += 1
        index += 1 + body[index]
        codes = []
        while index < len(body):
            length = int.from_bytes(body[index:index + 2], "big")
            topic_filter, options = body[index + 2:index + 2 + length].decode(), body[index + 2 + length]
            index += 3 + length
            self.subscriptions.append((topic_filter, options))
            if self.suback_code is None:
                connection.filters.append((topic_filter, options))
                codes.append(options & 3)
            else:
                codes.append(self.suback_code)
        connection.send(bytes([0x90]) + varint(3 + len(codes)) + packet_id + b"\x00" + bytes(codes))

    def publish(self, connection, flags, body):
        qos, retain = (flags >> 1) & 3, bool(flags & 1)
        size = int.from_bytes(body[:2], "big")
        topic, index = body[2:2 + size].decode(), 2 + size
        packet_id = body[index:index + 2] if qos else None
        index += 2 if qos else 0
        index += 1 + body[index]
        payload = body[index:]
        self.published.append((topic, payload, qos, retain))
        if qos and self.ack_publishes:
            connection.send(b"\x40\x03" + packet_id + bytes([self.puback_code]))
        self.inject(topic, payload, qos=min(qos, 1))
