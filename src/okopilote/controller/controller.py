import logging
import threading
from time import time
from statistics import mean

logger = logging.getLogger(__name__)


class Controller(threading.Thread):
    """
    Control the boiler to keep rooms warm.
    """

    @property
    def accept_ctrl(self):
        return self.boiler.accept_control if self.boiler else None

    def __init__(
        self,
        boiler=None,
        roomset=None,
        period=10.0,
        low_watermark_gen=-0.3,
        high_watermark_gen=0.4,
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

        self.fireon_allowed = None
        self.setpoint_delta = 0

        # Delay to wait between each cycle, in seconds
        self.wait_delay = self.period
        # Temperature deviation threshold to decide wether we force the system
        # to heat or not.
        self.set_offset = None
        # Used to terminate the thread
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.errors = []
        self.warnings = []

        # Boiler data
        self.boiler_gen_heat = None
        self.futur_circulator_state = None
        self.force_heat = False
        # Engine (boiler) starter
        self.starter = False
        # Track boiler status in order to avoid changing it too often
        self.boiler_change_time = None

    def run(self):
        try:
            logger.info("Controller started")
            while not self.event.is_set():
                self._do_core_stuff()
                self.event.wait(self.wait_delay)
        except Exception as e:
            logger.exception(f"FATAL ERROR: {e}")
            self.errors.append(f"FATAL ERROR: {e}")
        try:
            self.boiler.release_heating()
        except Exception:
            pass
        logger.info("Controller stopped")

    def stop(self):
        """
        End the thread.
        """
        self.event.set()

    def _do_core_stuff(self):
        errors, warnings = [], []

        try:
            # Collect boiler data
            self.boiler.acquire()
        except Exception as e:
            errors.append(f"Failed to request boiler data: {e}")
            self.wait_delay = min(600, 2 * self.wait_delay)
            logger.error(errors[-1])
            self.errors = errors
            self.warnings = warnings
            return

        # Track boiler changes
        new_boiler_gen_heat = self.boiler.generating_heat
        if new_boiler_gen_heat is not self.boiler_gen_heat:
            if self.boiler_gen_heat is None and self.no_delay_on_start:
                self.boiler_change_time = None
            else:
                self.boiler_change_time = time()
            self.boiler_gen_heat = new_boiler_gen_heat

        # Allow or not fire on the boiler
        if (
            self.boiler_change_time is not None
            and self.boiler_change_time > time() - self.boiler_min_off
        ):
            self.fireon_allowed = False
        else:
            self.fireon_allowed = True

        # Check that the controller is requested
        if not self.boiler.accept_control:
            self.errors = errors
            self.warnings = warnings
            self.wait_delay = self.period
            return

        # Compute offset for temperature setpoint
        if self.boiler.generating_heat or self.boiler.heat_very_high:
            self.set_offset = self.hi_watermk_gen
            self.starter = False
        elif self.boiler.delivering_heat and self.boiler.heat_high:
            self.set_offset = self.hi_watermk_deliv
            self.starter = False
        elif self.starter:
            self.set_offset = self.hi_watermk_gen
        elif self.boiler.heat_high:
            self.set_offset = self.lo_watermk_deliv
        else:
            self.set_offset = self.lo_watermk_gen

        # Sync rooms
        try:
            self.roomset.controller_sync(temp_set_offset=self.set_offset)
        except Exception as e:
            errors.append("Rooms sync: {}".format(e))
            logger.error(errors[-1])
        for id_, r in self.roomset.rooms.items():
            if r.temp_deviation is None:
                warnings.append(f"Room '{id_}' doesn't know its temperature deviation")

        # Calculate room setpoint delta.
        # Boilers may define their water temperature set point function of the delta
        # between ambiant temperature and temperature set point. For this reason, we
        # compute an optimized delta to send to the boiler regulation.
        # The formula is: delta = √(mean(X1², X2², …, Xn²))
        # with Xi = negative deviation of room i or zéro.
        room_squares = []
        for r in self.roomset.rooms.values():
            # Ignore rooms with outdated temperature measures
            if r.sync_time > (time() - self.room_sync_expir):
                if r.temp_deviation and r.temp_deviation < 0:
                    room_squares.append(r.temp_deviation**2)
                else:
                    # A non-negative will become 0
                    room_squares.append(0)

        self.setpoint_delta = mean(room_squares) ** 0.5

        # Make a decision
        if round(self.setpoint_delta, 2) > 0:
            if (
                self.boiler.generating_heat
                or self.boiler.heat_high
                or self.fireon_allowed
                or self.force_heat
            ):
                self.force_heat = True
                # Force until upper offset is risen
                if self.set_offset in [self.lo_watermk_gen, self.lo_watermk_deliv]:
                    self.starter = True
            else:
                self.force_heat = False
                warnings.append(
                    "Can't force heating because the boiler is off for less than "
                    f"{self.boiler_min_off} seconds"
                )
                logger.warning(warnings[-1])
        else:
            self.setpoint_delta = 0
            self.force_heat = False

        # Advertise present or futur circulator state to rooms
        self.futur_circulator_state = self.boiler.delivering_heat or self.force_heat
        try:
            self.roomset.controller_sync(circulator_runs=self.futur_circulator_state)
        except Exception as e:
            errors.append(f"Rooms sync: {e}")
            logger.error(errors[-1])

        # Apply the decision
        try:
            if self.force_heat:
                self.boiler.force_heating(self.setpoint_delta)
            else:
                self.boiler.release_heating()
        except Exception as e:
            verb = "force" if self.force_heat else "release"
            errors.append(f"Failed to {verb} heating: {e}")
            logger.error(errors[-1])

        self.errors = errors
        self.warnings = warnings
        self.wait_delay = self.period

    def dump(self):
        """Dump internal state as JSON"""

        dump = {k: v for k, v in vars(self).items() if k[0] != "_"}
        dump["is_alive"] = self.is_alive()
        dump["boiler"] = self.boiler.dump()
        return dump
