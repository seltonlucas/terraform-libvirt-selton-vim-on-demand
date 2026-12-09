"""A small MQTT 5.0 client for the event path: connect, subscribe, publish and receive over TCP.

Standard library only. It speaks the part of MQTT 5.0 the pipeline needs and refuses the rest: QoS 0 and 1 (never 2),
no TLS, no will, no shared subscriptions, no topic aliases. Properties that arrive from the broker are skipped, not read.
Section numbers refer to the OASIS standard of 7 March 2019.
"""
import collections
import secrets
import socket
import time

PINGREQ = b"\xc0\x00"
DISCONNECT = b"\xe0\x00"
MAX_VARINT = 268435455
MAX_STRING = 65535
# The largest packet the client reads. A length above it is refused before the body is read.
MAX_PACKET = 1 << 20
CONNACK, PUBLISH, PUBACK, SUBACK, PINGRESP, DISCONNECT_PACKET = 2, 3, 4, 9, 13, 14
REASONS = {
    0x80: "unspecified error", 0x81: "malformed packet", 0x82: "protocol error", 0x83: "implementation specific error",
    0x84: "unsupported protocol version", 0x85: "client identifier not valid", 0x86: "bad user name or password", 0x87: "not authorized",
    0x88: "server unavailable", 0x89: "server busy", 0x8A: "banned", 0x8E: "session taken over", 0x8F: "topic filter invalid",
    0x90: "topic name invalid", 0x95: "packet too large", 0x96: "message rate too high", 0x97: "quota exceeded",
    0x99: "payload format invalid", 0x9A: "retain not supported", 0x9B: "QoS not supported", 0x9F: "connection rate exceeded",
}


class MqttError(Exception):
    """Anything that makes the connection unusable."""


class ProtocolError(MqttError):
    """The broker sent something the standard does not allow, or something this client never asked for."""


class Refused(MqttError):
    """The broker answered the CONNECT with a failure code."""

    def __init__(self, reason):
        super().__init__("the broker refused the connection: " + reason_text(reason))
        self.reason = reason


def reason_text(code):
    return "0x%02x %s" % (code, REASONS.get(code, "unknown reason"))


Message = collections.namedtuple("Message", "topic payload qos retain dup packet_id")


def encode_varint(value):
    """Variable byte integer, section 1.5.5."""
    if type(value) is not int or not 0 <= value <= MAX_VARINT:
        raise ValueError("a variable byte integer holds 0 to %d" % MAX_VARINT)
    out = bytearray()
    while True:
        byte, value = value % 128, value // 128
        out.append(byte | 0x80 if value else byte)
        if not value:
            return bytes(out)


def decode_varint(data, offset=0):
    """Return (value, offset after it)."""
    value = 0
    for index in range(4):
        if offset + index >= len(data):
            raise ProtocolError("a variable byte integer is cut short")
        byte = data[offset + index]
        value += (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return value, offset + index + 1
    raise ProtocolError("a variable byte integer is longer than four bytes")


def encode_string(text):
    """UTF-8 string with a two byte length, section 1.5.4. NUL is not allowed."""
    raw = text.encode("utf-8")
    if len(raw) > MAX_STRING or "\x00" in text:
        raise ValueError("an MQTT string has at most %d bytes and no NUL" % MAX_STRING)
    return len(raw).to_bytes(2, "big") + raw


def _read_string(data, offset):
    if offset + 2 > len(data):
        raise ProtocolError("a string is cut short")
    end = offset + 2 + int.from_bytes(data[offset:offset + 2], "big")
    if end > len(data):
        raise ProtocolError("a string runs past the end of the packet")
    try:
        return data[offset + 2:end].decode("utf-8"), end
    except UnicodeDecodeError:
        raise ProtocolError("a string is not UTF-8") from None


def _packet(first_byte, body):
    return bytes([first_byte]) + encode_varint(len(body)) + body


def check_topic(topic):
    """A topic name, as a PUBLISH carries it: no wildcard, not empty (section 4.7)."""
    if not isinstance(topic, str) or not topic or "+" in topic or "#" in topic or "\x00" in topic or len(topic.encode("utf-8")) > MAX_STRING:
        raise ValueError("invalid topic name")
    return topic


def check_filter(topic_filter):
    """A topic filter: '#' only as the whole last level, '+' only as a whole level (section 4.7.1)."""
    if not isinstance(topic_filter, str) or not topic_filter or "\x00" in topic_filter or len(topic_filter.encode("utf-8")) > MAX_STRING:
        raise ValueError("invalid topic filter")
    levels = topic_filter.split("/")
    for index, level in enumerate(levels):
        if "#" in level and (level != "#" or index != len(levels) - 1):
            raise ValueError("invalid topic filter: '#' must be the whole last level")
        if "+" in level and level != "+":
            raise ValueError("invalid topic filter: '+' must be a whole level")
    return topic_filter


def _packet_id(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("a packet identifier is 1 to 65535")
    return value.to_bytes(2, "big")


def connect_packet(client_id, keepalive=30, username=None, password=None):
    """CONNECT with a clean start and no will (section 3.1)."""
    if password is not None and username is None:
        raise ValueError("a password needs a user name")
    if type(keepalive) is not int or not 0 <= keepalive <= 65535:
        raise ValueError("keep alive is 0 to 65535 seconds")
    flags, payload = 0x02, encode_string(client_id)
    if username is not None:
        flags |= 0x80
        payload += encode_string(username)
    if password is not None:
        raw = password.encode("utf-8") if isinstance(password, str) else bytes(password)
        if len(raw) > MAX_STRING:
            raise ValueError("the password is too long")
        flags |= 0x40
        payload += len(raw).to_bytes(2, "big") + raw
    return _packet(0x10, encode_string("MQTT") + bytes([5, flags]) + keepalive.to_bytes(2, "big") + b"\x00" + payload)


def subscribe_packet(packet_id, topic_filter, qos=1, retain_handling=2):
    """SUBSCRIBE for one filter (section 3.8). Retain handling 2: no retained message is sent at subscription."""
    if qos not in (0, 1) or retain_handling not in (0, 1, 2):
        raise ValueError("QoS is 0 or 1 and retain handling 0, 1 or 2")
    body = _packet_id(packet_id) + b"\x00" + encode_string(check_filter(topic_filter)) + bytes([qos | retain_handling << 4])
    return _packet(0x82, body)


def publish_packet(topic, payload, qos=0, packet_id=None, retain=False):
    """PUBLISH (section 3.3). QoS 1 carries a packet identifier; QoS 2 is not offered."""
    if qos not in (0, 1):
        raise ValueError("only QoS 0 and 1 are offered")
    if (qos == 1) != (packet_id is not None):
        raise ValueError("QoS 1 needs a packet identifier and QoS 0 has none")
    body = encode_string(check_topic(topic)) + (_packet_id(packet_id) if qos else b"") + b"\x00" + bytes(payload)
    return _packet(0x30 | qos << 1 | (1 if retain else 0), body)


def puback_packet(packet_id):
    return _packet(0x40, _packet_id(packet_id))


def parse_publish(flags, body):
    """The PUBLISH a broker delivers: flags are the low nibble of the first byte, body what follows the length."""
    qos = (flags >> 1) & 3
    if qos != 0 and qos != 1:
        raise ProtocolError("a PUBLISH with QoS %d arrived, but only QoS 0 and 1 were asked for" % qos)
    topic, offset = _read_string(body, 0)
    packet_id = None
    if qos:
        if offset + 2 > len(body):
            raise ProtocolError("a PUBLISH with QoS 1 has no packet identifier")
        packet_id = int.from_bytes(body[offset:offset + 2], "big")
        offset += 2
        if packet_id == 0:
            raise ProtocolError("packet identifier 0")
    length, offset = decode_varint(body, offset)
    if offset + length > len(body):
        raise ProtocolError("the properties run past the end of the packet")
    return Message(topic, bytes(body[offset + length:]), qos, bool(flags & 1), bool(flags & 8), packet_id)


class Client:
    """One connection: ``connect()``, then ``subscribe()`` and ``listen()``, or ``publish()``.

    The client keeps no session: it connects with a clean start, so nothing sent while it was away is delivered later.
    A message with QoS 1 is acknowledged after the handler returns, so a handler that raises leaves it unacknowledged.
    """

    def __init__(self, host, port=1883, client_id=None, keepalive=30, username=None, password=None, timeout=10.0, ping_every=None, patience=None):
        self.host, self.port, self.keepalive = host, port, keepalive
        self.client_id = client_id or "odim-" + secrets.token_hex(4)
        self.username, self.password, self.timeout = username, password, timeout
        self._ping_every = ping_every if ping_every is not None else (keepalive / 2 if keepalive else None)
        self._patience = patience if patience is not None else max(keepalive, 1)
        self._sock, self._next_id, self._last_sent, self._ping_sent = None, 0, 0.0, None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.close()

    def connect(self):
        packet = connect_packet(self.client_id, self.keepalive, self.username, self.password)
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as error:
            raise MqttError("cannot connect to %s:%s (%s)" % (self.host, self.port, type(error).__name__)) from None
        try:
            self._send(packet)
            answer = self._read_packet(self.timeout)
            if answer is None:
                raise MqttError("no CONNACK within %g s" % self.timeout)
            kind, _, body = answer
            if kind != CONNACK or len(body) < 2:
                raise ProtocolError("expected a CONNACK, got packet type %d" % kind)
            if body[1] >= 0x80:
                raise Refused(body[1])
        except MqttError:
            self._sock.close()
            self._sock = None
            raise

    def subscribe(self, topic_filter, qos=1, retain_handling=2):
        packet_id = self._new_id()
        self._send(subscribe_packet(packet_id, topic_filter, qos, retain_handling))
        body = self._await(SUBACK, packet_id)
        length, offset = decode_varint(body, 2)
        codes = body[offset + length:]
        if len(codes) != 1:
            raise ProtocolError("a SUBACK for one filter holds %d reason codes" % len(codes))
        if codes[0] >= 0x80:
            raise MqttError("the broker refused the subscription to %s: %s" % (topic_filter, reason_text(codes[0])))

    def publish(self, topic, payload, qos=1, retain=False):
        if qos == 0:
            self._send(publish_packet(topic, payload, 0, None, retain))
            return
        packet_id = self._new_id()
        self._send(publish_packet(topic, payload, 1, packet_id, retain))
        body = self._await(PUBACK, packet_id)
        if len(body) > 2 and body[2] >= 0x80:
            raise MqttError("the broker refused the message: " + reason_text(body[2]))

    def listen(self, handler, stop=None, poll=0.2):
        """Call ``handler(message)`` for every message until ``stop()`` is true. A lost connection raises MqttError."""
        wait = min(poll, self._ping_every) if self._ping_every else poll
        while stop is None or not stop():
            packet = self._read_packet(wait)
            if packet is not None:
                kind, flags, body = packet
                if kind == PUBLISH:
                    message = parse_publish(flags, body)
                    handler(message)
                    if message.qos == 1:
                        self._send(puback_packet(message.packet_id))
                elif kind == PINGRESP:
                    self._ping_sent = None
                elif kind == DISCONNECT_PACKET:
                    raise MqttError(_disconnect_text(body))
                else:
                    raise ProtocolError("unexpected packet type %d while listening" % kind)
            self._keep_alive()

    def close(self):
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.sendall(DISCONNECT)
        except OSError:
            pass
        sock.close()

    def _new_id(self):
        self._next_id = self._next_id % 65535 + 1
        return self._next_id

    def _send(self, raw):
        if self._sock is None:
            raise MqttError("not connected")
        try:
            self._sock.sendall(raw)
        except OSError as error:
            raise MqttError("connection closed while sending (%s)" % type(error).__name__) from None
        self._last_sent = time.monotonic()

    def _keep_alive(self):
        if self._ping_every is None:
            return
        now = time.monotonic()
        if self._ping_sent is not None:
            if now - self._ping_sent > self._patience:
                raise MqttError("the broker stopped answering: no PINGRESP for %g s" % self._patience)
        elif now - self._last_sent >= self._ping_every:
            self._send(PINGREQ)
            self._ping_sent = now

    def _await(self, kind, packet_id):
        """The body of the next ``kind`` packet that carries ``packet_id``; a PINGRESP in between is fine, anything else is not."""
        name = "SUBACK" if kind == SUBACK else "PUBACK"
        end = time.monotonic() + self.timeout
        while True:
            packet = self._read_packet(end - time.monotonic()) if end > time.monotonic() else None
            if packet is None:
                raise MqttError("no %s within %g s" % (name, self.timeout))
            got, _, body = packet
            if got == PINGRESP:
                continue
            if got == DISCONNECT_PACKET:
                raise MqttError(_disconnect_text(body))
            if got != kind or body[:2] != packet_id.to_bytes(2, "big"):
                raise ProtocolError("expected a %s, got packet type %d" % (name, got))
            return body

    def _read_packet(self, wait):
        """Return (type, flags, body), or None when no packet begins within ``wait`` seconds."""
        if self._sock is None:
            raise MqttError("not connected")
        try:
            self._sock.settimeout(wait)
            try:
                first = self._sock.recv(1)
            except TimeoutError:
                return None
            if not first:
                raise MqttError("the broker closed the connection")
            self._sock.settimeout(self.timeout)
            length = 0
            for index in range(4):
                byte = self._receive(1)[0]
                length += (byte & 0x7F) << (7 * index)
                if not byte & 0x80:
                    break
            else:
                raise ProtocolError("a remaining length is longer than four bytes")
            if length > MAX_PACKET:
                raise ProtocolError("a packet of %d bytes is larger than the %d this client accepts" % (length, MAX_PACKET))
            return first[0] >> 4, first[0] & 0x0F, self._receive(length) if length else b""
        except TimeoutError:
            raise MqttError("the connection stalled in the middle of a packet") from None
        except OSError as error:
            raise MqttError("connection closed (%s)" % type(error).__name__) from None

    def _receive(self, count):
        data = bytearray()
        while len(data) < count:
            chunk = self._sock.recv(count - len(data))
            if not chunk:
                raise MqttError("the broker closed the connection in the middle of a packet")
            data += chunk
        return bytes(data)


def _disconnect_text(body):
    return "the broker ended the session: " + reason_text(body[0] if body else 0)
