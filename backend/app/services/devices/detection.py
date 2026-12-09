"""Decide which physical device a data source belongs to.

The rule this module exists to enforce: **over-split, never over-merge.**

A wrong split is visible and reversible - an extra device appears in the list and
someone merges it. A wrong merge silently pools two units' samples into one stream,
produces no symptom, and may not be noticed until the data is in an analysis, at
which point the samples cannot be separated again. Every ambiguity here therefore
resolves toward "these are two devices until a person says otherwise".

Concretely:

- Only a STRONG identity claim - provider-issued, stable for the life of the unit,
  different for two same-model units owned by one person - may group data sources
  on its own.
- A WEAK claim groups only within a single route, and only on an exact match of the
  provider's own model string. That reproduces what a provider already asserts
  ("these rows came from a fenix 8") without inventing anything.
- Nothing groups across routes automatically. The same ring seen through Oura's API
  and through Apple Health shares no identifier, so the link is inferred from
  evidence and confirmed by a person. See ``propose_cross_route_links``.
- Two strong claims that resolve to different devices are not reconciled here. They
  become a proposal, because a claim that has moved is either a re-paired device or
  a genuine second unit and only a human can tell which.
"""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select

from app.constants.devices_map import (
    DEVICE_NAMES,
    HANDSET_DEVICE_TYPES,
    infer_device_type_from_source_name,
    is_accessory_writer,
    reconcile_device_type,
)
from app.database import DbSession
from app.models import DataSource, Device, DeviceIdentity, EventRecord, UserConnection
from app.repositories.device_repository import SYSTEM_ACTOR, DeviceRepository
from app.schemas.enums import (
    STRONG_IDENTITY_KINDS,
    DeviceIdentityKind,
    DeviceType,
    IdentityConfidence,
    LabelSource,
    ProviderName,
)
from app.services.devices.identity import (
    IdentityClaim,
    claims_from_data_source,
    data_source_writer_id,
    grouping_claim,
    legacy_declared_sensor_claims,
    relaying_host_model,
)
from app.utils.device_registry import is_apple_hardware_code, relayed_brand, resolve_brand
from app.utils.structured_logging import get_logger

log = get_logger(__name__)

# A proposal is worth a person's attention at or above this score. Not an
# auto-accept threshold - there is deliberately no score at which the system links
# two devices by itself, because the cost of being wrong is asymmetric and the
# evidence available (brand, type, session overlap) cannot distinguish "the same
# ring by two routes" from "two identical rings worn on alternate nights".
PROPOSAL_MIN_SCORE = 60.0

# Recorded against the moves a change to an account's own settings makes. A process,
# so the devices it touches stay detection's to rearrange on the next change.
ACCOUNT_SETTINGS_ACTOR = "system:account-settings"

# Two sessions this close are treated as the same event seen twice. Aggregator
# relays re-timestamp and re-round, so an exact match is too strict; a wider window
# starts matching genuinely different sessions on the same night.
SESSION_MATCH_TOLERANCE = timedelta(minutes=20)


class DeviceDetectionService:
    def __init__(self, repo: DeviceRepository | None = None):
        self.repo = repo or DeviceRepository()

    def resolve_for_data_source(
        self,
        db_session: DbSession,
        data_source: DataSource,
        extra_claims: list[IdentityClaim] | None = None,
        actor: str = SYSTEM_ACTOR,
        reported_device_type: DeviceType | None = None,
    ) -> Device | None:
        """Attribute a data source to a device, creating one if warranted.

        Returns None when there is nothing to go on - a provider that reports no
        device and no identifying claim. That is a normal resting state, not a
        failure: the source stays unattributed until either a later sync carries a
        signal or a person links it by hand. Inventing a device from an empty
        signal would produce a registry entry that looks like evidence.

        Also returns None when a person has deliberately detached this source.
        Attribution is write-once for detection, but a NULL device_id otherwise reads
        as "never attributed" and the next sync re-attaches what someone just removed
        - the detach survives only until the following batch, which is indistinguishable
        from the feature not working. ``attribution_locked_at`` is what makes the two
        states different; linking the source again clears it.

        ``reported_device_type`` is the classification the platform itself declared,
        where the route reports one at all; see
        ``services/sdk/device_resolution.extract_reported_device_type``. It is applied
        to the data source before the early return below, because the type describes
        the source rather than its attribution and a detached source still deserves a
        correct one.
        """
        provider = getattr(data_source.provider, "value", data_source.provider)
        account_scope, declared_sensor = self._account_context(db_session, data_source)

        self._apply_reported_device_type(db_session, data_source, reported_device_type, declared_sensor)

        if data_source.attribution_locked_at is not None:
            return None

        claims = list(
            claims_from_data_source(
                provider,
                data_source.device_model,
                data_source.source,
                account_scope,
                declared_sensor,
                source_app_id=data_source.source_app_id,
            )
        )
        if extra_claims:
            claims.extend(extra_claims)
        if not claims:
            return None

        device, conflicts = self._resolve(
            db_session,
            data_source.user_id,
            provider,
            data_source,
            claims,
            declared_sensor,
            reported_device_type,
            account_scope,
        )
        if device is None:
            return None

        identified = any(c.kind in STRONG_IDENTITY_KINDS and c.confidence is IdentityConfidence.STRONG for c in claims)
        for claim in claims:
            if self.repo.add_claim(db_session, device, claim, actor=actor) is None:
                # A weak claim (the model string) is shared by identical units by definition, so another
                # unit holding it is not a sign that this one is the same: the strong claim decided that.
                if identified and claim.confidence is not IdentityConfidence.STRONG:
                    continue
                other = self.repo.find_by_claim(db_session, data_source.user_id, claim)
                if other is not None and other.id != device.id:
                    conflicts.add(other.id)

        # Re-attributing a data source that already belongs to another device is the
        # merge this whole module exists to avoid: it moves history from one unit to
        # another with no review and no way to see that it happened. Attribution is
        # therefore write-once for detection - only a person moves an attributed
        # source, through merge/split or an explicit link.
        already = data_source.device_id
        if already is not None and already != device.id:
            conflicts.add(device.id)
            device = self.repo.get(db_session, already) or device

        # A claim that now points somewhere else means either a re-paired device or a
        # second unit. Both are real possibilities and the data cannot tell them
        # apart, so nothing moves and the pair goes to a human.
        for other_id in conflicts:
            if other_id == device.id:
                continue
            self.repo.upsert_proposal(
                db_session,
                user_id=data_source.user_id,
                device_a=device.id,
                device_b=other_id,
                score=PROPOSAL_MIN_SCORE,
                evidence={"reason": "identity_claim_conflict", "route": provider},
                actor=actor,
            )

        self._fill_unknown_device_type(db_session, device, reported_device_type, actor)

        self.repo.touch_seen(db_session, device)
        if already is None:
            self.repo.attach_data_source(
                db_session,
                data_source,
                device,
                actor=actor,
                reason="Auto-detected from provider identity claims",
            )
        return device

    def reattribute(self, db_session: DbSession, data_source: DataSource, actor: str) -> bool:
        """Move a source to the device its account's settings now name. True if it moved.

        For a change a person made to the account itself - declaring the unit behind
        it, or withdrawing that - which changes what every source on it should be
        filed under. Ingest never does this: attribution is write-once for detection,
        so a sync cannot move history between devices behind anyone's back. Here a
        person has said what the data is, and the move is that statement applied.

        Left alone: a source someone detached, and one whose device a person has
        touched (labelled, merged, linked by hand), since that is a judgement this
        must not overwrite. A source already on the right device does not move and
        writes nothing.

        Withdrawing a declaration puts a source back on the device it was moved off
        when the declaration was made, if that device still exists. Resolving afresh
        would use only what the data source stores, and on a route with a stronger
        identifier than its model string ingest knew more than that.
        """
        if data_source.attribution_locked_at is not None:
            return False
        current = data_source.device_id
        if current is not None and self.repo.touched_by_person(db_session, current):
            return False

        provider = getattr(data_source.provider, "value", data_source.provider)
        account_scope, declared_sensor = self._account_context(db_session, data_source)
        claims = claims_from_data_source(
            provider,
            data_source.device_model,
            data_source.source,
            account_scope,
            declared_sensor,
            source_app_id=data_source.source_app_id,
        )
        target: Device | None = None
        if not declared_sensor and current is not None:
            previous = self.repo.device_before_move(db_session, data_source.id, current, actor)
            if previous is not None:
                target = self.repo.get(db_session, previous)
                claims = []
        if target is None and claims:
            target, _ = self._resolve(
                db_session,
                data_source.user_id,
                provider,
                data_source,
                claims,
                declared_sensor,
                account_scope=account_scope,
            )
        if target is not None:
            for claim in claims:
                self.repo.add_claim(db_session, target, claim, actor=SYSTEM_ACTOR)

        target_id = target.id if target is not None else None
        if target_id == current:
            return False
        self.repo.attach_data_source(
            db_session,
            data_source,
            target,
            actor=actor,
            reason="The account's device attribution changed",
        )
        return True

    def _only_this_account(self, db_session: DbSession, device: Device, data_source: DataSource) -> bool:
        """Whether every source on ``device`` arrived through ``data_source``'s account."""
        return all(
            other.user_connection_id == data_source.user_connection_id
            for other in self.repo.data_sources_for_device(db_session, device.id)
        )

    @staticmethod
    def _account_context(db_session: DbSession, data_source: DataSource) -> tuple[str | None, str | None]:
        """(account scope, declared sensor) for the connection this source arrived through.

        The scope is the provider's own id for the account rather than the connection
        row's, because it has to survive a disconnect and reconnect: the row is
        replaced, the athlete is not, and a scope that changed would split one unit's
        history in half every time somebody re-authorised.

        Both are None for a source with no connection - a one-off file import, or a
        row that predates connections being recorded - which leaves every rule below
        behaving exactly as it did before either existed.
        """
        if data_source.user_connection_id is None:
            return None, None
        connection = db_session.get(UserConnection, data_source.user_connection_id)
        if connection is None:
            return None, None
        scope = connection.provider_user_id or str(connection.id)
        return scope, connection.sensor_label

    @staticmethod
    def _apply_reported_device_type(
        db_session: DbSession,
        data_source: DataSource,
        reported: DeviceType | None,
        declared_sensor: str | None,
    ) -> None:
        """Record the classification the platform itself declared for this source.

        Health Connect is the route this exists for: a record's ``Metadata`` may carry
        a ``Device`` with a manufacturer, a model and a type enum, so a writer that
        fills it in has said what kind of hardware produced the samples.

        Nothing arrives here from Apple. ``HKDevice`` has no category field, so a
        ``deviceType`` on an Apple payload is the iOS SDK's own inference rather than a
        platform classification - and at the SDK versions in the field it is inferred
        from the handset's ``productType``, so every relayed stream claims "phone".
        ``extract_reported_device_type`` filters by route before anything reaches this
        method; that filter is what stops a report overwriting a relayed wearable's
        type with its carrier's.

        A declared sensor still wins outright. It is a person's assertion about the
        instrument actually worn, and a Health Connect writer knows no more about that
        than HealthKit does: an app paired with a chest strap through a watch reports
        the watch, because the watch is what it talks to.

        Applied on every sync rather than only at row creation, for two reasons. Rows
        predating this carry a type inferred from strings, and a writer that starts
        populating ``Device`` correctly should fix what it already wrote. It is only
        ever an upgrade - a sync that declares nothing leaves the stored type alone -
        so a route that never reports one cannot erase what inference established.
        """
        if reported is None or declared_sensor:
            return

        try:
            current = DeviceType(data_source.device_type) if data_source.device_type else DeviceType.UNKNOWN
        except ValueError:
            # A stored value no longer in the enum. Treated as no classification at
            # all rather than preserved: device_type is a string column precisely so
            # that adding a type is not a migration, and the cost of that is a row
            # that can hold a value this build does not know how to rank.
            current = DeviceType.UNKNOWN

        resolved = reconcile_device_type(reported, current)
        if resolved is current:
            return

        object.__setattr__(data_source, "device_type", resolved.value)
        db_session.flush()

    def _fill_unknown_device_type(
        self,
        db_session: DbSession,
        device: Device,
        reported: DeviceType | None,
        actor: str,
    ) -> None:
        """Give an unclassified device the type the platform declared for it.

        The data source carries the classification either way, but the device is what
        a person reads in the list, and a relayed stream is exactly the case where it
        would otherwise stay blank: the device is created from the writing app's name,
        which for a package id like ``com.ultrahuman.app`` names no body part at all.

        Only ever fills a blank. A device's type is hand-editable and detection
        proposes rather than decides, so a type already set - by an earlier sync or by
        a person - stands. Nobody sets a type to "unknown" on purpose, which is what
        makes UNKNOWN safe to treat as unset.

        A reported PHONE is dropped on a relayed device for the same reason it is
        dropped when one is created: the platform is describing the handset this
        device's data was relayed through, not the device.
        """
        if reported is None or device.device_type != DeviceType.UNKNOWN.value:
            return
        if reported in HANDSET_DEVICE_TYPES and device.host_model_raw is not None:
            return

        self.repo.update_fields(
            db_session,
            device,
            {"device_type": reported.value},
            actor=actor,
            reason="Device type declared by the platform that reported the data",
        )

    def _resolve(
        self,
        db_session: DbSession,
        user_id: UUID,
        provider: str,
        data_source: DataSource,
        claims: list[IdentityClaim],
        declared_sensor: str | None = None,
        reported_device_type: DeviceType | None = None,
        account_scope: str | None = None,
    ) -> tuple[Device | None, set[UUID]]:
        """Find the device these claims name, or create one. Returns (device, conflicts)."""
        conflicts: set[UUID] = set()

        # 1. Strong claims first. These are the only ones allowed to group on their own.
        strong = [c for c in claims if c.kind in STRONG_IDENTITY_KINDS and c.confidence is IdentityConfidence.STRONG]
        matched: dict[UUID, Device] = {}
        for claim in strong:
            found = self.repo.find_by_claim(db_session, user_id, claim)
            if found is not None:
                matched[found.id] = found

        if matched:
            # More than one strong claim resolving to different devices is exactly the
            # ambiguous case: pick deterministically (oldest wins, so repeated syncs
            # do not oscillate) and let the rest surface as a proposal.
            chosen = min(matched.values(), key=lambda d: (d.created_at, str(d.id)))
            conflicts.update(d_id for d_id in matched if d_id != chosen.id)
            return chosen, conflicts

        # The one case where the route's model string is not about this device at all:
        # a third-party app relaying through HealthKit or Health Connect reports the
        # host that ran it. Every app on that host reports the same string, so grouping
        # on it pools unrelated brands into one device.
        writer = declared_sensor or data_source_writer_id(provider, data_source.source, data_source.source_app_id)
        host_model = relaying_host_model(provider, data_source.device_model, writer, bool(declared_sensor))

        # 2. Within-route match on the grouping key: the provider's own model string,
        #    or - where a third-party app is relaying - that app paired with the host it
        #    relayed through. identity.grouping_claim builds whichever applies and says
        #    why the pair rather than the writer alone. Either way the key is scoped to
        #    this route, so an identical value on another route never pulls the two
        #    together.
        kinds = {DeviceIdentityKind.AGGREGATOR_WRITER_MODEL, DeviceIdentityKind.MODEL_STRING}
        group_claim = next((c for c in claims if c.kind in kinds and c.route == provider), None)
        if group_claim is not None:
            found = self.repo.find_by_claim(db_session, user_id, group_claim)
            # Not a device that a strong claim already identifies as another unit: two straps
            # of one model share the model string, and the serials are what tell them apart.
            if found is not None and not self._another_unit(db_session, found, strong):
                return found, conflicts
            if (found := self._find_by_writer_name(db_session, user_id, provider, data_source, writer)) is not None:
                return found, conflicts

        # A declared sensor's device may predate its current key; see
        # identity.legacy_declared_sensor_claims. The caller adds the current key to it.
        # Only within this account: off Strava the old keys were not scoped to one, and
        # matching another account's strap would pool two units.
        if declared_sensor:
            for legacy in legacy_declared_sensor_claims(
                provider, declared_sensor, data_source.device_model, account_scope
            ):
                found = self.repo.find_by_claim(db_session, user_id, legacy)
                if found is not None and self._only_this_account(db_session, found, data_source):
                    return found, conflicts

        # 3. Nothing matched. Create, but only when the route said something about the
        #    hardware: a device built purely from an app bundle id would be "whatever
        #    writes as com.ouraring.oura", which is a writer, not a unit. A relayed
        #    stream clears that bar - the platform did report hardware, just the wrong
        #    piece of it - and a source carrying no model and no host stays unattributed
        #    until a person links it, which is a normal resting state.
        if group_claim is None:
            return None, conflicts

        if host_model is not None or declared_sensor:
            device = self._create_relayed(
                db_session, user_id, provider, data_source, host_model, declared_sensor, reported_device_type
            )
        else:
            # model_display is left for a person to set. The hardware table names
            # model_raw when the device is read, so a code the table learns later -
            # or a name it corrects - reaches this device too; a name copied in here
            # would freeze whatever the table said today, which is how every Ultra 2
            # came to be stored as a Series 8.
            if is_apple_hardware_code(data_source.device_model) and data_source.device_model not in DEVICE_NAMES:
                log.warning(
                    "Apple hardware code is not in devices_map/apple.py; shown by family until it is added",
                    data_source_device_model=data_source.device_model,
                )
            device = self.repo.create(
                db_session,
                user_id=user_id,
                device_type=data_source.device_type or DeviceType.UNKNOWN.value,
                brand=resolve_brand(_provider_enum(provider), data_source.device_model, data_source.source),
                model_raw=data_source.device_model,
                model_display=None,
                actor=SYSTEM_ACTOR,
                reason=f"First seen on the {provider} route",
                detected=True,
            )
        return device, conflicts

    def _another_unit(self, db_session: DbSession, device: Device, strong: list[IdentityClaim]) -> bool:
        """Whether ``device`` holds a strong identity of a kind these claims state, with another value.

        A strong claim distinguishes two same-model units, so a device that holds a different one
        of the same kind on the same route is the other unit, whatever model string they share.
        """
        if not strong:
            return False
        held = {
            (i.route, i.id_kind, i.id_value)
            for i in db_session.query(DeviceIdentity).filter(DeviceIdentity.device_id == device.id).all()
            if i.confidence == IdentityConfidence.STRONG.value
        }
        for claim in strong:
            same_kind = {value for route, kind, value in held if route == claim.route and kind == claim.kind.value}
            if same_kind and claim.value not in same_kind:
                return True
        return False

    def _find_by_writer_name(
        self,
        db_session: DbSession,
        user_id: UUID,
        provider: str,
        data_source: DataSource,
        writer: str | None,
    ) -> Device | None:
        """The device a relayed writer was grouped under when its key used the display name.

        Grouping keys on a relay route were built from ``data_source.source`` - on
        HealthKit the source's display name - before the writer's bundle id was
        preferred (see identity.data_source_writer_id). A device created under the old
        key is found through it, and the caller adds the new key to it, so the next new
        source from that writer joins the device it already has instead of opening a
        second one beside it.

        Not for an accessory writer: the old key there ("Bluetooth Device||iPhone18,1")
        pooled every accessory relayed through the phone, which is the grouping this
        change exists to stop.
        """
        name = data_source.source
        if not name or not writer or name == writer or is_accessory_writer(name) or is_accessory_writer(writer):
            return None
        legacy = grouping_claim(provider, name, data_source.device_model)
        if legacy is None or legacy.kind is not DeviceIdentityKind.AGGREGATOR_WRITER_MODEL:
            return None
        return self.repo.find_by_claim(db_session, user_id, legacy)

    def _create_relayed(
        self,
        db_session: DbSession,
        user_id: UUID,
        provider: str,
        data_source: DataSource,
        host_model: str | None,
        declared_sensor: str | None = None,
        reported_device_type: DeviceType | None = None,
    ) -> Device:
        """Create the device behind a stream whose only model string named its carrier.

        Everything the platform reported about hardware describes the phone, so none of
        it is written where it would read as this device's own: ``model_raw`` stays
        NULL and the phone goes to ``host_model_raw``. What is left is the writing
        app's name, which is a weak but honest signal - it is the brand the person
        installed - and the device it produces is a starting point to correct rather
        than an answer. Correcting it is the point: ``model_display``, ``brand_display``
        and the type are all editable, and a hand-set label pins the device against
        later detection.

        A declared sensor takes the same shape and the same treatment. A chest strap
        recorded through a watch is a relay by another name - the watch carried the
        strap's beats exactly as a phone carries a headband's - so the watch goes to
        ``host_model_raw`` and the strap becomes the device. The difference is only in
        where the knowledge came from: the relay case is inferred from the model
        naming a phone, and this one was declared on the connection because no
        provider exposes it. The label it produces is stronger, not weaker, for that.

        ``host_model`` is None only for a declared sensor on a record that named no
        recorder at all: the sensor is then simply the unit, with nothing carrying it.
        """
        # A declared sensor plays the writer's part here: it is the instrument that
        # produced the data, and the reported model is the recorder that carried it.
        writer = declared_sensor or data_source.source
        brand = relayed_brand(_provider_enum(provider), writer)

        # Not data_source.device_type: that was inferred from the host's model and says
        # "phone" for every relayed stream. The writer's name is the only description of
        # the hardware left, and UNKNOWN where it names nothing - unless the platform
        # declared a type of its own, which on Health Connect it sometimes does and
        # which beats reading a package name.
        #
        # A declared PHONE is dropped here rather than trusted: reaching this branch
        # means the model string named the host, so a report agreeing that this is a
        # phone is describing the same carrier and would classify the relayed device
        # as the handset it was relayed through.
        reported = None if reported_device_type in HANDSET_DEVICE_TYPES else reported_device_type
        device_type = reconcile_device_type(reported, infer_device_type_from_source_name(writer))

        return self.repo.create(
            db_session,
            user_id=user_id,
            device_type=device_type,
            brand=brand,
            model_raw=None,
            model_display=None,
            host_model_raw=host_model,
            # The writing app's name, as an auto label: it is what the person recognises
            # in the list, and being auto it never blocks a hand-set name.
            label=writer,
            label_source=LabelSource.AUTO,
            actor=SYSTEM_ACTOR,
            reason=(
                f"Declared sensor {writer} recorded by {host_model or 'an unnamed recorder'}"
                if declared_sensor
                else f"Relayed through {provider} by {writer or 'an unnamed app'} on {host_model}"
            ),
            detected=True,
        )

    # --- cross-route proposals ---------------------------------------------------

    def propose_cross_route_links(
        self,
        db_session: DbSession,
        user_id: UUID,
        actor: str = SYSTEM_ACTOR,
    ) -> list[dict]:
        """Score pairs of devices that may be one unit seen by two routes.

        No identifier is shared across routes, so the evidence is indirect:

        - brand and device type agreement, which is necessary and nowhere near
          sufficient - a user can own two Oura rings;
        - temporal overlap of the same measurement, which is the real discriminator,
          because one ring cannot produce two genuinely different sleep sessions on
          the same night.

        Returns the proposals written, highest score first. Nothing is linked here.
        """
        devices = self.repo.list_for_user(db_session, user_id, include_retired=False)
        by_route: dict[UUID, set[str]] = {
            d.id: {c.route for c in self.repo.claims_for_device(db_session, d.id)} for d in devices
        }

        written: list[dict] = []
        for i, left in enumerate(devices):
            for right in devices[i + 1 :]:
                # Same route means the within-route rules already had their say; if they
                # kept these apart, they are two devices on that route.
                if by_route.get(left.id, set()) & by_route.get(right.id, set()):
                    continue
                score, evidence = self._score_pair(db_session, left, right)
                if score < PROPOSAL_MIN_SCORE:
                    continue
                proposal = self.repo.upsert_proposal(
                    db_session,
                    user_id=user_id,
                    device_a=left.id,
                    device_b=right.id,
                    score=score,
                    evidence=evidence,
                    actor=actor,
                )
                if proposal is not None:
                    written.append({"device_a": left.id, "device_b": right.id, "score": score, "evidence": evidence})

        written.sort(key=lambda p: p["score"], reverse=True)
        return written

    def _score_pair(self, db_session: DbSession, left: Device, right: Device) -> tuple[float, dict]:
        """Score two devices as candidates for the same unit, 0-100, with the evidence.

        Brand and type agreement are a gate, not a score: without them the pair is not
        a candidate at all. Session overlap carries the weight, because it is the only
        signal that separates "one unit, two routes" from "two units of the same model".
        """
        brand_match = bool(left.brand and right.brand and left.brand.casefold() == right.brand.casefold())
        type_match = left.device_type == right.device_type
        if not (brand_match and type_match):
            return 0.0, {"brand_match": brand_match, "type_match": type_match}

        overlap, compared = self._session_overlap(db_session, left, right)
        evidence = {
            "brand_match": True,
            "type_match": True,
            "sessions_compared": compared,
            "overlap_fraction": round(overlap, 3),
        }

        # Too few shared nights to mean anything. Say so rather than scoring on noise:
        # two sessions that happen to align is not evidence, and a proposal that claims
        # it is teaches the reviewer to stop reading the evidence.
        if compared < 3:
            evidence["note"] = "insufficient overlapping sessions to judge"
            return 0.0, evidence

        return round(40.0 + 60.0 * overlap, 2), evidence

    def _session_overlap(self, db_session: DbSession, left: Device, right: Device) -> tuple[float, int]:
        """Fraction of the rarer device's sessions that the other also recorded.

        Uses the rarer side as the denominator so a device with far more history does
        not dilute a real match: if every one of a 30-night ring's sessions appears in
        a 300-night stream, that is a strong signal, not a 10% one.
        """
        left_sessions = self._session_starts(db_session, left.id)
        right_sessions = self._session_starts(db_session, right.id)
        if not left_sessions or not right_sessions:
            return 0.0, 0

        smaller, larger = (
            (left_sessions, right_sessions)
            if len(left_sessions) <= len(right_sessions)
            else (right_sessions, left_sessions)
        )
        matches = sum(1 for start in smaller if any(abs(start - other) <= SESSION_MATCH_TOLERANCE for other in larger))
        return matches / len(smaller), len(smaller)

    @staticmethod
    def _session_starts(db_session: DbSession, device_id: UUID, limit: int = 400) -> list[datetime]:
        """Sleep session start times attributed to a device, newest first."""
        stmt = (
            select(EventRecord.start_datetime)
            .join(DataSource, DataSource.id == EventRecord.data_source_id)
            .where(DataSource.device_id == device_id, EventRecord.category == "sleep")
            .order_by(EventRecord.start_datetime.desc())
            .limit(limit)
        )
        return [row for row in db_session.scalars(stmt).all() if row is not None]


def _provider_enum(provider: str) -> ProviderName:
    try:
        return ProviderName(provider)
    except ValueError:
        return ProviderName.UNKNOWN
