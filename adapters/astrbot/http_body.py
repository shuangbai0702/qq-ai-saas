"""Bounded aiohttp response reads for JSON tool endpoints."""
import asyncio


async def read_bounded(content,limit):
    """Read through EOF or one byte past the limit for caller-specific rejection."""
    try:
        return await content.readexactly(limit+1)
    except asyncio.IncompleteReadError as error:
        return error.partial
