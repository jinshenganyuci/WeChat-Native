package ledger

// Epoch increases globally within a single ledger, including A -> B -> A.
// The idempotency scope intentionally omits epoch. An old key in a new
// epoch must conflict, not silently authorize a new action.
const schema = `
CREATE TABLE identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    ledger TEXT NOT NULL,
    installation TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL DEFAULT '',
    epoch INTEGER NOT NULL DEFAULT 0 CHECK(epoch>=0)
);
CREATE TABLE actions (
    id TEXT PRIMARY KEY NOT NULL,
    client TEXT NOT NULL,
    installation TEXT NOT NULL,
    account TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK(epoch>0),
    idem TEXT NOT NULL,
    digest BLOB NOT NULL,
    request BLOB,
    dependency TEXT NOT NULL,
    deadline INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','preparing','submitting','unknown','sent','failed','cancelled','expired')),
    reason TEXT NOT NULL DEFAULT '',
    created INTEGER NOT NULL,
    updated INTEGER NOT NULL,
    permit TEXT NOT NULL DEFAULT '',
    native TEXT NOT NULL DEFAULT '',
    check_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE(client,installation,account,idem),
    CHECK((state IN ('submitting','unknown','sent','failed')) = (permit<>'') OR (state='failed' AND permit='')),
    CHECK(state<>'sent' OR native<>''),
    CHECK(request IS NOT NULL OR state IN ('sent','failed','cancelled','expired'))
);
CREATE UNIQUE INDEX native_owner ON actions(installation,account,native) WHERE native<>'';
CREATE INDEX work ON actions(epoch,state,created);
CREATE INDEX checks ON actions(epoch,check_at) WHERE state='unknown';
CREATE INDEX due ON actions(deadline) WHERE state IN ('queued','preparing');
CREATE TABLE streams (
    client TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    latest INTEGER NOT NULL DEFAULT 0,
    floor INTEGER NOT NULL DEFAULT 0,
    ack INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(client,epoch),
    CHECK(0<=floor AND floor<=latest AND 0<=ack AND ack<=latest)
);
CREATE TABLE events (
    client TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    event_id TEXT UNIQUE NOT NULL,
    occurred INTEGER NOT NULL,
    kind TEXT NOT NULL,
    data BLOB NOT NULL,
    PRIMARY KEY(client,epoch,seq),
    FOREIGN KEY(client,epoch) REFERENCES streams(client,epoch)
);
PRAGMA user_version=1;
`

// Apply this after creating the original schema or opening an M2 database,
// inside the same transaction that recovers any interrupted actions.
const nativeSchema = `
CREATE TABLE people (
    client TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK(epoch>0),
    person TEXT NOT NULL,
    start_after INTEGER NOT NULL DEFAULT -1,
    PRIMARY KEY(client,epoch,person)
) WITHOUT ROWID;
CREATE TABLE inbox_cursor (
    epoch INTEGER PRIMARY KEY, position INTEGER NOT NULL DEFAULT -1,
    generation INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE incoming (
    client TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK(epoch>0),
    message_id TEXT NOT NULL,
    event_id TEXT NOT NULL UNIQUE REFERENCES events(event_id) ON DELETE CASCADE,
    sender TEXT NOT NULL,
    PRIMARY KEY(client,epoch,message_id)
) WITHOUT ROWID;
CREATE INDEX incoming_sender ON incoming(client,epoch,sender);
PRAGMA user_version=2;
`

// Only M4 messages read from an authorized inbox page have a native locator.
// Historical rows stay NULL. The event FK removes the locator on pruning.
const attachmentSchema = `
ALTER TABLE incoming ADD COLUMN local_id INTEGER CHECK(local_id>0);
PRAGMA user_version=3;
`

// Rows from a build that did not track attempts cannot prove that they
// haven't already requested a native download. Preserve read access only.
const downloadSchema = `
ALTER TABLE incoming ADD COLUMN download_claimed INTEGER NOT NULL DEFAULT 0 CHECK(download_claimed IN (0,1));
UPDATE incoming SET download_claimed=1 WHERE local_id IS NOT NULL;
PRAGMA user_version=4;
`

const transcriptSchema = `
ALTER TABLE incoming ADD COLUMN transcript_claimed INTEGER NOT NULL DEFAULT 0 CHECK(transcript_claimed IN (0,1));
PRAGMA user_version=5;
`

// Keep only a digest, scope and verified receipt. No text, URL or favorite
// list is persisted. A committed row is a permanent single-use native permit.
const favoritesSchema = `
CREATE TABLE IF NOT EXISTS favorite_claims (
    client TEXT NOT NULL,
    installation TEXT NOT NULL,
    account TEXT NOT NULL,
    idem TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK(epoch>0),
    digest BLOB NOT NULL CHECK(length(digest)=32),
    native_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'unknown' CHECK(state IN ('unknown','local','synced')),
    PRIMARY KEY(client,installation,account,idem),
    CHECK((native_id='') = (state='unknown'))
) WITHOUT ROWID;
PRAGMA user_version=6;
`

// A removed room retains a temporary watermark until the shared cursor has
// passed it. Otherwise an owner's unscanned questions could be replayed into
// their private profile immediately after switching off the room profile.
const roomSchema = `
CREATE TABLE IF NOT EXISTS room_grants (
    client TEXT NOT NULL,
    epoch INTEGER NOT NULL CHECK(epoch>0),
    room TEXT NOT NULL,
    active INTEGER NOT NULL CHECK(active IN (0,1)),
    pair_digest TEXT NOT NULL,
    start_after INTEGER NOT NULL DEFAULT -1,
    PRIMARY KEY(client,epoch,room)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS room_sources (
    event_id TEXT PRIMARY KEY REFERENCES incoming(event_id) ON DELETE CASCADE,
    room TEXT NOT NULL,
    via_room INTEGER NOT NULL CHECK(via_room IN (0,1)),
    owner_quote INTEGER NOT NULL DEFAULT 0 CHECK(owner_quote IN (0,1))
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS room_source_lookup ON room_sources(room);
PRAGMA user_version=7;
`
