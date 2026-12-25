"""Keeps a YouTube playlist of IM@S songs.

This program talks to YouTube only through the official YouTube Data API. It does not detect songs: the
notifier (``imas_ytm``) notes the title, the singers and the ID of each song it finds in ``songs_pool.json``
(``songs_existing.json`` for the back catalogue), and here they are added by their IDs.
"""
