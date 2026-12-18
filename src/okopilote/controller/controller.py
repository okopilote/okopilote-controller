import logging
import threading
from time import time
from statistics import mean
from types import SimpleNamespace

logger = logging.getLogger(__name__)


class Controller(threading.Thread):
    """Control the boiler to keep rooms warm"""

    def __init__(
        self,
        boiler,
        roomset,
        period=10,
        low_watermark_gen=-0.3,
        high_watermark_gen=0.3,
        low_watermark_avail=-0.1,
        high_watermark_avail=0.0,
        boiler_min_off=1200.0,
        no_delay_on_start=False,
        room_sync_expiration=600,
        dry_run=False,
    ):

        super().__init__(name="controller")

        self.boiler = boiler
        if dry_run:
            self.boiler.enable_dry_run_mode()
        self.roomset = roomset
        self.period = period
        self.lo_watermk_gen = low_watermark_gen
        self.hi_watermk_gen = high_watermark_gen
        self.lo_watermk_deliv = low_watermark_avail
        self.hi_watermk_deliv = high_watermark_avail
        self.boiler_min_off = boiler_min_off
        self.no_delay_on_start = no_delay_on_start
        self.dry_run = dry_run
        self.room_sync_expir = room_sync_expiration
        self.livedata = None

        # Delay to wait between each cycle, in seconds
        self.wait_delay = self.period
        # Used to terminate the thread
        self._event = threading.Event()
        self._lock = threading.Lock()
        self.errors = []
        self.warnings = []

        # Boiler data
        self._prev_boiler_gen_heat = None
        self._prev_force_heat = False
        # Engine… no, *boiler* starter
        self._prev_starter = False
        # Track boiler status in order to avoid changing it too often
        self._prev_boiler_change_time = None

    @property
    def accept_ctrl(self):
        return self.boiler.accept_control if self.boiler else None

    def dump(self):
        """Dump internal state as JSON"""
        dump = {
            k: v
            for k, v in vars(self).items()
            if not k.startswith("_") or k.startswith("_prev_")
        }
        dump["is_alive"] = self.is_alive()
        dump["boiler"] = self.boiler.dump()
        return dump

    def run(self):
        try:
            logger.info("Controller started")
            while not self._event.is_set():
                self._do_core_stuff()
                self._event.wait(self.wait_delay)
        except Exception as e:
            logger.exception(f"FATAL ERROR: {e}")
            self.errors.append(f"FATAL ERROR: {e}")
        try:
            self.boiler.release_heating()
            self._sync_rooms(circulator_runs=False)
        except Exception:
            pass
        logger.info("Controller stopped")

    def stop(self):
        """
        End the thread.
        """
        logging.info("Shutdown order received")
        self._event.set()

    def _compute_anti_overheating_offset(self):
        """Compute the minimum offset to be used to avoid boiler overheating"""
        offset = None
        if self.boiler.heat_very_high and not self.boiler.generating_heat:
            # Overheating counter-measure: rise offset to keep rooms heating
            # Default arbitrary offset: just slightly higher than normal heating offset
            offset = round(self.hi_watermk_gen + 0.1, 1)
            # If possible, a better offset will be just enough to force at least one
            # room to heat.
            if self.roomset.set_offset is not None:
                self._sync_rooms(temp_set_offset=self.roomset.set_offset)
                deviations = self._get_room_deviations()
                if deviations:
                    offset = round(self.roomset.set_offset + min(deviations) + 0.1, 1)

        return offset

    def _compute_boiler_change_time(self):
        """Track boiler change time"""
        if self.boiler.generating_heat is self._prev_boiler_gen_heat:
            return self._prev_boiler_change_time
        else:
            # Has the program been recently started?
            if self._prev_boiler_gen_heat is None and self.no_delay_on_start:
                return None
            else:
                verb = "now" if self.boiler.generating_heat else "no more"
                logger.info(f"Boiler is {verb} heating")
                return time()

    def _compute_fire_on_authz(self, last_boiler_change):
        """Allow or not fire on the boiler"""
        if (
            last_boiler_change is not None
            and last_boiler_change > time() - self.boiler_min_off
        ):
            return False
        else:
            return True

    def _compute_heat_enforcing(
        self, fire_on_allowed, set_offset, starter, setpoint_delta, warnings
    ):
        """Make a decision on enforcing heat or not"""
        if setpoint_delta > 0:
            if (
                self.boiler.generating_heat
                or self.boiler.heat_high
                or fire_on_allowed
                or self._prev_force_heat
            ):
                force_heat = True
                # Force until upper offset is risen
                if set_offset in [self.lo_watermk_gen, self.lo_watermk_deliv]:
                    starter = True
            else:
                force_heat = False
                warnings.append(
                    "Can't force heating because the boiler is off for less than "
                    f"{self.boiler_min_off} seconds"
                )
                logger.warning(warnings[-1])
        else:
            force_heat = False

        return force_heat, starter

    def _compute_setpoint_delta(self):
        """Calculate room setpoint delta"""
        # Boilers may define their water temperature set point function of the delta
        # between ambiant temperature and temperature set point. For this reason, we
        # compute an optimized delta to send to the boiler regulation.
        # The formula is: delta = √(mean(X1², X2², …, Xn²))
        # with Xi = negative deviation of room i or zéro.
        squares = [min(0, i) ** 2 for i in self._get_room_deviations()]
        return round(mean(squares) ** 0.5, 4)

    def _compute_setpoint_offset(self, minimum_offset=None):
        """Compute offset, for temperature setpoint, and starter"""
        starter = self._prev_starter
        if self.boiler.generating_heat:
            offset = self.hi_watermk_gen
            starter = False
        elif self.boiler.delivering_heat and self.boiler.heat_high:
            offset = self.hi_watermk_deliv
            starter = False
        elif self._prev_starter:
            offset = self.hi_watermk_gen
        elif self.boiler.heat_high:
            offset = self.lo_watermk_deliv
        else:
            offset = self.lo_watermk_gen

        if minimum_offset is not None:
            return max(offset, minimum_offset), starter
        else:
            return offset, starter

    def _do_core_stuff(self):
        self.wait_delay = self.period
        self.errors = []
        self.warnings = []
        # Store live data in a structure in order to dump it later easily
        ld = SimpleNamespace()

        try:
            # Collect boiler data
            self.boiler.acquire()
        except Exception as e:
            self.errors.append(f"Failed to request boiler data: {e}")
            logger.error(self.errors[-1])
            self.wait_delay = min(600, 2 * self.wait_delay)
            return

        boiler_change_time = self._compute_boiler_change_time()
        ld.fire_on_allowed = self._compute_fire_on_authz(boiler_change_time)

        # Check that the controller is requested
        if not self.boiler.accept_control:
            self.livedata = ld
            return

        ld.anti_overheat_offset = self._compute_anti_overheating_offset()
        ld.set_offset, starter = self._compute_setpoint_offset(ld.anti_overheat_offset)

        # Sync rooms
        self._sync_rooms(temp_set_offset=ld.set_offset)
        for id_, r in self.roomset.rooms.items():
            if r.temp_deviation is None:
                self.warnings.append(f"Room '{id_}': no known temperature deviation")

        ld.setpoint_delta = self._compute_setpoint_delta()
        force_heat, starter = self._compute_heat_enforcing(
            fire_on_allowed=ld.fire_on_allowed,
            set_offset=ld.set_offset,
            starter=starter,
            setpoint_delta=ld.setpoint_delta,
            warnings=self.warnings,
        )

        # Advertise present or futur circulator state to rooms
        ld.futur_circulator_state = self.boiler.delivering_heat or force_heat
        self._sync_rooms(circulator_runs=ld.futur_circulator_state)

        # Apply the decision
        try:
            if force_heat:
                self.boiler.force_heating(ld.setpoint_delta)
            else:
                self.boiler.release_heating()
        except Exception as e:
            verb = "force" if force_heat else "release"
            self.errors.append(f"Failed to {verb} heating: {e}")
            logger.error(self.errors[-1])

        # Now that the cycle is over, store data outside of this scope
        self._prev_boiler_gen_heat = self.boiler.generating_heat
        self._prev_starter = starter
        self._prev_force_heat = force_heat
        self._prev_boiler_change_time = boiler_change_time
        self.livedata = vars(ld)

    def _get_room_deviations(self):
        """Get room temperature deviations relatives to their offset"""
        room_deviations = []
        now = time()
        for i in self.roomset.rooms.values():
            # Ignore rooms with outdated temperature measures
            if (
                i.sync_time > (now - self.room_sync_expir)
                and i.temp_deviation is not None
            ):
                room_deviations.append(i.temp_deviation)

        return room_deviations

    def _sync_rooms(self, **kwargs):
        """Synchronize roomset data with the real rooms"""
        try:
            self.roomset.controller_sync(**kwargs)
        except Exception as e:
            self.errors.append(f"Rooms sync: {e}")
            logger.error(self.errors[-1])
