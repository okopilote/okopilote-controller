import logging
import sys
from configparser import ConfigParser
from importlib import import_module

from .api import API
from .controller import Controller
from .room import RoomSet

logger = logging.getLogger(__name__)


def _create_api(app, conf):
    kwargs = {}
    if "api" in conf:
        api_conf = conf["api"]
        if "listen_addr" in api_conf:
            kwargs["host"] = api_conf.get("listen_addr")
        if "listen_port" in api_conf:
            kwargs["port"] = api_conf.get("listen_port")

    return API(app, **kwargs)


def _create_controller(conf, dry_run=None):
    # Create boiler instance from mandatory boiler configuration
    try:
        boiler_conf = conf["boiler"]
        boiler_conf_module = conf["boiler"]["module"]
    except KeyError:
        logger.fatal("Config file: no 'boiler' section or no 'module' key in it")
        sys.exit(1)
    else:
        boiler_module = import_module(boiler_conf_module)
        boiler = boiler_module.from_conf(boiler_conf)

    # Create room set
    if "rooms" in conf and "url" in conf["rooms"]:
        roomset = RoomSet(URIs=conf["rooms"]["url"].split())
    else:
        roomset = RoomSet()

    # Set optional controller options
    kwargs = {}
    if "controller" in conf:
        ctrl_conf = conf["controller"]
        if "period" in ctrl_conf:
            kwargs["period"] = ctrl_conf.getint("period")
        if "low_watermark_gen" in ctrl_conf:
            kwargs["low_watermark_gen"] = ctrl_conf.getfloat("low_watermark_gen")
        if "high_watermark_gen" in ctrl_conf:
            kwargs["high_watermark_gen"] = ctrl_conf.getfloat("high_watermark_gen")
        if "low_watermark_avail" in ctrl_conf:
            kwargs["low_watermark_avail"] = ctrl_conf.getfloat("low_watermark_avail")
        if "high_watermark_avail" in ctrl_conf:
            kwargs["high_watermark_avail"] = ctrl_conf.getfloat("high_watermark_avail")
        if "boiler_min_off" in ctrl_conf:
            kwargs["boiler_min_off"] = ctrl_conf.getint("boiler_min_off")
        if "no_delay_on_start" in ctrl_conf:
            kwargs["no_delay_on_start"] = ctrl_conf.getboolean("no_delay_on_start")
        if "room_sync_expiration" in ctrl_conf:
            kwargs["room_sync_expiration"] = ctrl_conf.getint("room_sync_expiration")
        if dry_run is not None:
            kwargs["dry_run"] = dry_run

    return Controller(boiler, roomset, **kwargs)


class App:

    def __init__(self, config_file, dry_run=None):
        self.config_file = config_file
        self.dry_run = dry_run

    def run(self):
        conf = ConfigParser()
        with open(self.config_file) as f:
            conf.read_file(f)

        controller = _create_controller(conf, dry_run=self.dry_run)
        controller.start()
        api = _create_api(controller, conf)
        api.start()
        controller.stop()
