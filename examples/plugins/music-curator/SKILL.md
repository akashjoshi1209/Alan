---
name: music-curator
version: 0.1.0
description: Curate a personalized music session from the local taste profile.
author: alan
tags: [music, taste]
---

# Music Curator

When the user asks for music without a specific query:

1. Load the local taste profile (artists, genres, moods, dislikes).
2. Pick a seed combining top-rated items and recent feedback.
3. Start playback on the preferred service.
4. Ask for feedback after listening.

Respect dislikes strictly. Never replay a track rated 1-2 without asking.
