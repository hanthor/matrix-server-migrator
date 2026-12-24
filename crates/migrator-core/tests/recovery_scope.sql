-- The columns of Synapse's schema that the recovery scope reads, and one room
-- per kind of evidence. Run only on a disposable, empty database.
CREATE TABLE rooms (room_id text PRIMARY KEY, room_version text);
CREATE TABLE events (event_id text PRIMARY KEY, room_id text NOT NULL,
  outlier boolean NOT NULL, rejection_reason text, stream_ordering bigint NOT NULL);
CREATE TABLE room_memberships (event_id text PRIMARY KEY, membership text NOT NULL,
  forgotten integer DEFAULT 0);
CREATE TABLE current_state_events (event_id text PRIMARY KEY, room_id text NOT NULL,
  type text NOT NULL, state_key text NOT NULL);
CREATE TABLE local_current_membership (room_id text NOT NULL, user_id text NOT NULL,
  event_id text NOT NULL, membership text NOT NULL);
CREATE TABLE event_to_state_groups (event_id text PRIMARY KEY, state_group bigint NOT NULL);

INSERT INTO rooms VALUES ('!archived', '11'), ('!invited', NULL), ('!joined', '10'),
  ('!nobody', '10'), ('!outlier', '10'), ('!rejected', '10');
-- Backfilled events are negative, and an outlier can hold the high-water mark.
INSERT INTO events VALUES
  ('$arch-msg', '!archived', false, NULL, 11),
  ('$arch-leave', '!archived', false, NULL, 12),
  ('$arch-auth', '!archived', true, NULL, -3),
  ('$arch-bad', '!archived', false, 'auth_error', 13),
  ('$invite', '!invited', true, NULL, 14),
  ('$join', '!joined', false, NULL, 15),
  ('$out-leave', '!outlier', true, NULL, 42),
  ('$rej-msg', '!rejected', false, NULL, 16),
  ('$rej-leave', '!rejected', false, 'auth_error', 17);
INSERT INTO room_memberships VALUES ('$arch-leave', 'leave', 1), ('$invite', 'invite', 0),
  ('$join', 'join', 0), ('$out-leave', 'leave', NULL), ('$rej-leave', 'leave', 0),
  ('$remote-join', 'join', 0);
-- A remote member still joined to a departed room must not hide it.
INSERT INTO current_state_events VALUES
  ('$join', '!joined', 'm.room.member', '@a:example.org'),
  ('$remote-join', '!archived', 'm.room.member', '@b:notexample.org');
INSERT INTO local_current_membership VALUES
  ('!archived', '@a:example.org', '$arch-leave', 'leave'),
  ('!archived', '@b:notexample.org', '$remote-join', 'join'),
  ('!invited', '@a:example.org', '$invite', 'invite'),
  ('!joined', '@a:example.org', '$join', 'join'),
  ('!outlier', '@a:example.org', '$out-leave', 'leave'),
  ('!rejected', '@a:example.org', '$rej-leave', 'leave');
INSERT INTO event_to_state_groups VALUES ('$arch-msg', 1), ('$arch-leave', 2), ('$join', 3),
  ('$rej-msg', 4), ('$rej-leave', 5);
