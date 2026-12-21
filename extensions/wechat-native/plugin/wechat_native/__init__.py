"""User plugin. Disabled, unpaired and non-owner profiles register nothing."""


def register(ctx):
    from .hermes import activation
    if not activation.configured():
        return
    from .hermes.adapter import register as register_platform
    register_platform(ctx)
