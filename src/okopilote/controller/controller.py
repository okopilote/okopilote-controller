import logging
import threading
from time import time
from statistics import mean

from .cycle_state import CycleState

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
        CycleState.default_delay = period
        self.lo_watermk_gen = low_watermark_gen
        self.hi_watermk_gen = high_watermark_gen
        self.lo_watermk_deliv = low_watermark_avail
        self.hi_watermk_deliv = high_watermark_avail
        self.boiler_min_off = boiler_min_off
        self.no_delay_on_start = no_delay_on_start
        self.dry_run = dry_run
        self.room_sync_expir = room_sync_expiration
        # Used to terminate the thread
        self._event = threading.Event()
        self._lock = threading.Lock()
        self.errors = []
        self.warnings = []
        self._last_cycle = CycleState(None, None, None, False)

    def add_error(self, msg):
        self.errors.append(msg)
        logger.error(msg)

    def add_warning(self, msg):
        self.warnings.append(msg)
        logger.warning(msg)

    def dump(self):
        """Dump internal state as JSON"""
        dump = {k: v for k, v in vars(self).items() if not k.startswith("_")}
        dump["state"] = vars(self._last_cycle)
        dump["is_alive"] = self.is_alive()
        dump["boiler"] = self.boiler.dump()
        return dump

    def run(self):
        logger.info("Controller started")
        try:
            while not self._event.is_set():
                self._last_cycle = self._run_cycle()
                self._event.wait(self._last_cycle.next_delay)
        except Exception as e:
            logger.exception(f"FATAL ERROR: {e}")
            self.errors.append(f"FATAL ERROR: {e}")

        try:
            self.boiler.release_heating()
        except Exception as e:
            self.add_error(f"Failed to release heating: {e}")

        self._sync_rooms(circulator_runs=False)
        logger.info("Controller stopped")

    def stop(self):
        """End the thread"""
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
        if self.boiler.generating_heat is self._last_cycle.boiler_gen_heat:
            return self._last_cycle.boiler_change_time
        else:
            # Has the program been recently started?
            if self._last_cycle.boiler_gen_heat is None and self.no_delay_on_start:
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
        self, fire_on_allowed, set_offset, starter, setpoint_delta
    ):
        """Make a decision on enforcing heat or not"""
        if setpoint_delta > 0:
            if (
                self.boiler.generating_heat
                or self.boiler.heat_high
                or fire_on_allowed
                or self._last_cycle.force_heat
            ):
                force_heat = True
                # Force until upper offset is risen
                if set_offset in [self.lo_watermk_gen, self.lo_watermk_deliv]:
                    starter = True
            else:
                force_heat = False
                self.add_warning(
                    "Can't force heating because the boiler is off for less than "
                    f"{self.boiler_min_off} seconds"
                )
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
        """Compute offset for temperature setpoint, and starter"""
        starter = self._last_cycle.starter
        if self.boiler.generating_heat:
            offset = self.hi_watermk_gen
            starter = False
        elif self.boiler.delivering_heat and self.boiler.heat_high:
            offset = self.hi_watermk_deliv
            starter = False
        elif self._last_cycle.starter:
            offset = self.hi_watermk_gen
        elif self.boiler.heat_high:
            offset = self.lo_watermk_deliv
        else:
            offset = self.lo_watermk_gen

        if minimum_offset is not None:
            return max(offset, minimum_offset), starter
        else:
            return offset, starter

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

    def _run_cycle(self):
        # Create a new cycle state from the previous one
        c = self._last_cycle.next_cycle()
        self.errors, self.warnings = [], []
        # Collect boiler data
        try:
            self.boiler.acquire()
        except Exception as e:
            self.add_error(f"Failed to request boiler data: {e}")
            # Increment wait delay
            c.next_delay = max(3600, min(60, 1.5 * self._last_cycle.next_delay))
            return c

        c.boiler_gen_heat = self.boiler.generating_heat
        c.boiler_change_time = self._compute_boiler_change_time()
        c.fire_on_allowed = self._compute_fire_on_authz(c.boiler_change_time)
        # Check that the controller is requested
        if not self.boiler.accept_control:
            return c

        c.anti_overheat_offset = self._compute_anti_overheating_offset()
        c.set_offset, c.starter = self._compute_setpoint_offset(c.anti_overheat_offset)
        # Sync rooms
        self._sync_rooms(temp_set_offset=c.set_offset)
        for id_, r in self.roomset.rooms.items():
            if r.temp_deviation is None:
                self.add_warning(f"Room '{id_}': no known temperature deviation")

        c.setpoint_delta = self._compute_setpoint_delta()
        c.force_heat, c.starter = self._compute_heat_enforcing(
            fire_on_allowed=c.fire_on_allowed,
            set_offset=c.set_offset,
            starter=c.starter,
            setpoint_delta=c.setpoint_delta,
        )
        # Advertise present or futur circulator state to rooms
        c.futur_circulator_state = self.boiler.delivering_heat or c.force_heat
        self._sync_rooms(circulator_runs=c.futur_circulator_state)

        # Apply the decision
        try:
            if c.force_heat:
                self.boiler.force_heating(c.setpoint_delta)
            else:
                self.boiler.release_heating()
        except Exception as e:
            verb = "force" if c.force_heat else "release"
            self.add_error(f"Failed to {verb} heating: {e}")

        return c

    def _sync_rooms(self, **kwargs):
        """Synchronize roomset data with the real rooms"""
        try:
            self.roomset.controller_sync(**kwargs)
        except Exception as e:
            self.add_error(f"Rooms sync: {e}")
