"""Explicit synthetic counterpart of the blocking account-update SDK contract."""

from types import SimpleNamespace

from eventkit import Event


class SyntheticAccountRefresh:
    _cancelled_account = None

    @property
    def client(self):
        if "_client" not in self.__dict__:
            self.client = SimpleNamespace()
        return self._client

    @client.setter
    def client(self, client):
        client.reqAccountUpdates = self._cancel
        self._client = client

    def _cancel(self, subscribe, account):
        assert subscribe is False
        self._cancelled_account = account

    @property
    def accountValueEvent(self):
        if "_synthetic_account_value_event" not in self.__dict__:
            self._synthetic_account_value_event = Event()
        return self._synthetic_account_value_event

    def reqAccountUpdates(self, account):
        # Login already subscribed. Only a fresh subscription produces a download.
        if self._cancelled_account != account:
            return
        self._cancelled_account = None
        for row in self.accountValues() or ():
            if getattr(row, "account", "") == account:
                self.accountValueEvent.emit(row)


def with_synthetic_account_refresh(ib):
    refresh = SyntheticAccountRefresh()
    refresh.accountValues = ib.accountValues
    ib.client = refresh.client
    ib.accountValueEvent = refresh.accountValueEvent
    ib.reqAccountUpdates = refresh.reqAccountUpdates
    return ib
