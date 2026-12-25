"""Keeps a YouTube playlist of IM@S songs.

This program talks to YouTube only through the official YouTube Data API. It does not detect songs: the
notifier (``imas_ytm``) notes the title, the singers and the IDs of each song it finds in ``songs_pool.json``
(``songs_existing.json`` for the back catalogue). Here each song is searched for by title and singer, and
added when one of the hits has an ID that was noted. A song that no search finds is added by its ID in the end.
"""
