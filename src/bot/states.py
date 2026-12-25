"""Finite-state inputs that still keep bot responses inside one editable screen."""

from aiogram.fsm.state import State, StatesGroup


class AccountForm(StatesGroup):
    add_username = State()
    add_password = State()
    games = State()  # the game picker: typed text is a name, a store link or App IDs
    edit_value = State()
    goal = State()  # hours to boost for one game
    skips = State()  # games whose achievements are left alone
    import_mafiles = State()


class GuardCode(StatesGroup):
    waiting = State()
