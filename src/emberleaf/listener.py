"""The primary's side of the single-instance socket, on Qt's event loop.

:mod:`emberleaf.instance` binds the socket before Qt is even imported; this adopts the
listening descriptor and turns each incoming message into a signal.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .instance import decode

log = logging.getLogger(__name__)

#: A message is a short list of paths; anything far bigger is not one of ours.
MAX_MESSAGE_BYTES = 1024 * 1024


class InstanceListener(QObject):
    """Receives the files later launches hand over."""

    #: ``(absolute paths, startup id)``
    filesReceived = Signal(list, str)

    def __init__(self, descriptor: int, parent: QObject | None = None):
        super().__init__(parent)
        self._server = QLocalServer(self)
        if not self._server.listen(descriptor):
            log.warning("cannot listen for other launches: %s", self._server.errorString())
        self._server.newConnection.connect(self._accept)
        self._buffers: dict[QLocalSocket, bytearray] = {}

    @property
    def listening(self) -> bool:
        return self._server.isListening()

    def close(self) -> None:
        self._server.close()

    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            client = self._server.nextPendingConnection()
            self._buffers[client] = bytearray()
            client.readyRead.connect(lambda c=client: self._read(c))
            client.disconnected.connect(lambda c=client: self._finish(c))
            # Bytes may have arrived before the signals were connected.
            self._read(client)

    def _read(self, client: QLocalSocket) -> None:
        buffer = self._buffers.get(client)
        if buffer is None:
            return
        buffer.extend(bytes(client.readAll().data()))
        if b"\n" in buffer or len(buffer) > MAX_MESSAGE_BYTES:
            self._finish(client)

    def _finish(self, client: QLocalSocket) -> None:
        buffer = self._buffers.pop(client, None)
        if buffer is None:
            return
        # Closing our end is the sender's receipt: it waits for it before exiting.
        client.disconnectFromServer()
        client.deleteLater()
        if len(buffer) > MAX_MESSAGE_BYTES:
            log.warning("ignoring an oversized message from another launch")
            return
        files, startup_id = decode(bytes(buffer).split(b"\n", 1)[0])
        self.filesReceived.emit(files, startup_id)
