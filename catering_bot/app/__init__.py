"""Dialog layer: states, replies and the aiogram adapter.

`conversation.py` holds the whole dialog as plain async functions returning `Reply`
objects, so it can be tested without Telegram. `handlers.py` is the only module that
knows aiogram exists.
"""
