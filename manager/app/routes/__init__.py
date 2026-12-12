"""HTTP routes. Thin: each translates a request into a service call and back."""

from . import auth, instances, logs, mods, steam

ROUTERS = [auth.router, instances.router, logs.router, steam.router, mods.router]
