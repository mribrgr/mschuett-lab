// Einheitliche Begriffe (Copy-Deck). Du-Form, ruhig, ohne Fachjargon.

export const ACTION = {
  keep: { label: 'Behalten', stamp: 'BEHALTEN', done: 'behalten', key: '→' },
  delete: { label: 'Löschen', stamp: 'LÖSCHEN', done: 'zum Löschen vorgemerkt', key: '←' },
  archive: { label: 'Archiv', long: 'Ins Archiv', stamp: 'ARCHIV', done: 'kommt ins Archiv', key: '↑' },
  private: { label: 'Privat', long: 'Privat (nur NAS)', stamp: 'PRIVAT', done: 'bleibt privat – nur auf dem NAS', key: '↑' },
  later: { label: 'Später', stamp: 'SPÄTER', done: 'auf später geschoben', key: '↓' },
  split: { label: 'Einzeln ansehen', done: 'wird einzeln angesehen' },
};

export const STATUS = {
  keep: 'Behalten',
  delete: 'Löschen',
  archive: 'Archiv',
  private: 'Privat',
  open: 'Offen',
  mixed: 'Teilweise',
  empty: 'Leer',
};

export const TYPE = { folder: 'Ordner', pile: 'Stapel', file: 'Datei' };

export const T = {
  calm: 'Es wird nichts sofort gelöscht.',
  noIndexTitle: 'Noch kein Bestand da – der NAS meldet sich stündlich.',
  noIndexText: 'Sobald die erste Liste angekommen ist, geht es hier los. Du musst dafür nichts tun.',
  doneTitle: 'Alles gesichtet.',
  doneText: 'Jede Karte hat eine Entscheidung. Im Ergebnis siehst du, was bleibt und was weg kann – und kannst alles noch ändern.',
  scopeDoneTitle: 'Dieser Ordner ist fertig.',
  scopeDoneText: 'Alles darin hat eine Entscheidung.',
  offline: 'Nicht gespeichert – keine Verbindung.',
  failed: 'Das hat nicht geklappt. Versuch es gleich noch einmal.',
  loggedOut: 'Du bist abgemeldet.',
  retry: 'Nochmal',
  reload: 'Neu laden',
  later: 'Jetzt kommen die Karten, die du auf später geschoben hast.',
  icloudHint: 'Liegt in iCloud – nach dem Umsetzen bekommst du auf dem NAS eine Liste, was du in iCloud entfernen musst. Auf dem NAS bleibt alles erhalten.',
};

export function errorText(e) {
  if (!e) return T.failed;
  if (e.status === 0) return T.offline;
  if (e.status === 401) return T.loggedOut;
  if (e.status === 403) return 'Darauf hast du keinen Zugriff.';
  if (e.code === 'gone') return 'Das gibt es nicht mehr im Bestand – übersprungen.';
  if (e.code === 'no_index') return T.noIndexTitle;
  return T.failed;
}
