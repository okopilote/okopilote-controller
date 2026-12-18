class CycleState:
    """Store cycle state output across cycles"""

    # Delay to wait before running next cycle
    default_delay = 10

    def __init__(self, force_heat, boiler_change_time, boiler_gen_heat, starter):
        self.force_heat = force_heat
        # Track boiler status in order to avoid changing it too often
        self.boiler_change_time = boiler_change_time
        self.boiler_gen_heat = boiler_gen_heat
        # When the decision has been taken to heat, keep this direction until boiler is
        # on the way to heat.
        self.starter = starter
        self.next_delay = self.default_delay
        # Variables only exposed for reporting (not used as inputs in computations)
        self.fire_on_allowed = None
        self.anti_overheat_offset = None
        self.set_offset = None
        self.setpoint_delta = None
        self.futur_circulator_state = None

    def next_cycle(self):
        # Copy persistent states from previous cycle
        return type(self)(
            force_heat=self.force_heat,
            boiler_change_time=self.boiler_change_time,
            boiler_gen_heat=self.boiler_gen_heat,
            starter=self.starter,
        )
