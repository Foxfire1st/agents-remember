"""One tool server per seat: what runs before the product is loaded.

- ``forwarder.py`` is the command a harness starts for each thread of a seat.
- ``serve.py`` is the process a forwarder starts when the seat has no server; it takes the seat's
  socket and then loads the product (``mcp/seat_server.py``).
- ``place.py`` and ``wire.py`` are what the two share: where the socket lives, and what the two
  say to each other when a connection opens.

Every module here uses the standard library only at its top. The forwarder and the server's entry
are run by their file paths and load their neighbours by their paths, so that a thread's start
costs an interpreter start and a few small files, not the product.
"""
