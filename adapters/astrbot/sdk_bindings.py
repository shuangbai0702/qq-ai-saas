"""Class hooks owned by one live FishBot worker, including inherited methods."""
from contextlib import ExitStack

_MISSING=object()


def _restore(owner,name,original,installed):
    if vars(owner).get(name) is not installed:return
    if original is _MISSING:delattr(owner,name)
    else:setattr(owner,name,original)


class SdkBindings(ExitStack):
    def bind(self,owner,name,method):
        original=vars(owner).get(name,_MISSING)
        setattr(owner,name,method)
        self.callback(_restore,owner,name,original,method)
