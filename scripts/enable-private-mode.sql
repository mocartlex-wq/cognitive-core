-- Opt-in, single-admin installation only. Run once after a verified database backup.
-- Other accounts keep data, lose login and agent access. Their room credentials
-- are rotated. Never auto-run on a public or multi-owner installation.
-- Set COGCORE_PRIVATE_MODE=1 in the API environment in the same maintenance window.
-- The flag serves the UI and hides demo/pricing. DB restrictions survive a code rollback.
BEGIN;
SET LOCAL lock_timeout='4s';
LOCK TABLE accounts,sessions,agent_keys,user_tokens,email_verification_tokens,rooms IN SHARE ROW EXCLUSIVE MODE;
CREATE SCHEMA core_private;
REVOKE ALL ON SCHEMA core_private FROM PUBLIC;
CREATE TABLE core_private.permit(email text primary key,primary_owner boolean not null default false, inserted_at timestamptz default now());
INSERT INTO core_private.permit(email,primary_owner)
 SELECT lower(email),true FROM accounts WHERE is_admin AND email_verified AND deleted_at IS NULL;
DO $$BEGIN
 IF EXISTS (SELECT 1 FROM rooms WHERE owner_user_id IS NULL) THEN RAISE EXCEPTION 'Assign legacy rooms first'; END IF;
 IF (SELECT count(*) FROM core_private.permit)<>1 OR (SELECT count(*) FROM accounts WHERE is_admin)<>1 THEN RAISE EXCEPTION 'owner mismatch'; END IF;
END$$;
CREATE VIEW core_private.members AS SELECT a.user_id FROM accounts a JOIN core_private.permit p ON p.email=lower(a.email) WHERE a.deleted_at IS NULL;
CREATE TABLE core_private.previous_room_visibility AS SELECT id,is_public FROM rooms WHERE owner_user_id IN (SELECT user_id FROM core_private.members);
UPDATE rooms SET is_public=false WHERE id IN (SELECT id FROM core_private.previous_room_visibility);
UPDATE sessions SET revoked=true,revoked_at=now() WHERE user_id NOT IN (SELECT user_id FROM core_private.members) AND NOT revoked;
UPDATE agent_keys SET revoked_at=now() WHERE revoked_at IS NULL AND (owner_user_id IS NULL OR owner_user_id NOT IN (SELECT user_id FROM core_private.members));
UPDATE user_tokens SET revoked=true WHERE NOT revoked AND user_id!='owner' AND user_id NOT IN (SELECT user_id::text FROM core_private.members);
CREATE FUNCTION core_private.gate() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ok boolean;
BEGIN
 IF TG_TABLE_NAME='rooms' THEN NEW.is_public=false; RETURN NEW;
 ELSIF TG_TABLE_NAME IN ('accounts','email_verification_tokens') THEN
  SELECT EXISTS(SELECT 1 FROM core_private.permit WHERE email=lower(NEW.email)) INTO ok;
 ELSIF TG_TABLE_NAME='agent_keys' THEN
  ok=NEW.revoked_at IS NOT NULL OR NEW.owner_user_id IN (SELECT user_id FROM core_private.members);
 ELSIF TG_TABLE_NAME='sessions' THEN
  ok=NEW.revoked OR NEW.user_id IN (SELECT user_id FROM core_private.members);
 ELSE
  ok=NEW.revoked OR NEW.user_id IN (SELECT user_id::text FROM core_private.members);
 END IF;
 IF ok IS NOT TRUE THEN RAISE EXCEPTION 'Invitation required' USING ERRCODE='42501'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER private_mode BEFORE INSERT OR UPDATE OF email,last_login_at ON accounts FOR EACH ROW EXECUTE FUNCTION core_private.gate();
CREATE TRIGGER private_mode BEFORE INSERT ON email_verification_tokens FOR EACH ROW EXECUTE FUNCTION core_private.gate();
CREATE TRIGGER private_mode BEFORE INSERT OR UPDATE OF revoked,user_id ON sessions FOR EACH ROW EXECUTE FUNCTION core_private.gate();
CREATE TRIGGER private_mode BEFORE INSERT OR UPDATE OF revoked,user_id ON user_tokens FOR EACH ROW EXECUTE FUNCTION core_private.gate();
CREATE TRIGGER private_mode BEFORE INSERT OR UPDATE OF revoked_at,owner_user_id ON agent_keys FOR EACH ROW EXECUTE FUNCTION core_private.gate();
CREATE TRIGGER private_mode BEFORE INSERT OR UPDATE OF is_public ON rooms FOR EACH ROW EXECUTE FUNCTION core_private.gate();
CREATE FUNCTION core_private.withdraw(address text) RETURNS void LANGUAGE plpgsql AS $$
DECLARE member uuid;
BEGIN
 IF EXISTS(SELECT 1 FROM core_private.permit WHERE email=lower(address) AND primary_owner) THEN
   RAISE EXCEPTION 'Cannot revoke owner';
 END IF;
 DELETE FROM core_private.permit WHERE email=lower(address) AND NOT primary_owner;
 UPDATE email_verification_tokens SET used_at=now() WHERE lower(email)=lower(address) AND used_at IS NULL;
 FOR member IN SELECT user_id FROM accounts WHERE lower(email)=lower(address) LOOP
   UPDATE sessions SET revoked=true,revoked_at=now() WHERE user_id=member AND NOT revoked;
   UPDATE agent_keys SET revoked_at=now() WHERE owner_user_id=member AND revoked_at IS NULL;
   UPDATE user_tokens SET revoked=true WHERE user_id=member::text AND NOT revoked;
   UPDATE rooms SET is_public=false,api_key='rk_'||replace(gen_random_uuid()::text||gen_random_uuid()::text,'-','') WHERE owner_user_id=member;
 END LOOP;
END$$;
REVOKE ALL ON FUNCTION core_private.withdraw(text) FROM PUBLIC;
DO $$DECLARE address text; BEGIN
 FOR address IN SELECT a.email FROM accounts a WHERE a.user_id NOT IN (SELECT user_id FROM core_private.members) LOOP
  PERFORM core_private.withdraw(address);
 END LOOP;
END$$;
COMMIT;
