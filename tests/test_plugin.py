import pytest
from clavis.clients.fake import FakeRegisterClient
from clavis.clients.fakernet import FakernetRegisterClient
from clavis.core.errors import (
    BoardAlreadyAcquiringError,
    BoardConnectionError,
    BoardNotAcquiringError,
    BoardNotPoweredError,
    InvalidParameterError,
)
from clavis.schemas import BoardMetadata
from clavis.transport.udp import UdpTransport

from clavis_samidare.board import SamidareBoard
from clavis_samidare.config import SamidareConfig
from clavis_samidare.plugin import create_board, load_parameters, plugin
from clavis_samidare.registers import (
    ACQUISITION_ARM_REGISTER,
    CAPTURE_ABI_MAGIC,
    CAPTURE_ABI_REGISTER,
    CALIBRATION_DEBUG_HIGH_REGISTER,
    CALIBRATION_DEBUG_LOW_REGISTER,
    CALIBRATION_DETAIL_STATUS_REGISTER,
    CALIBRATION_FAILED,
    CALIBRATION_FAILED_HIGH_REGISTER,
    CALIBRATION_FAILED_LOW_REGISTER,
    CALIBRATION_READY,
    CALIBRATION_STATUS_REGISTER,
    DELAY_ADJUST_INIT_REGISTER,
    EVENT_SOURCE_REGISTER,
    LOCAL_START_REGISTER,
    PON_REGISTER,
    RECEIVER_STATUS_REGISTER,
    RUN_ACTIVE,
    RUN_ARMED,
    RUN_CAPTURE_PRIMED,
    RUN_RECEIVER_READY,
    RUN_STATUS_REGISTER,
    SAMPA_RESET_REGISTER,
    SAMPA_RESET_REQUEST,
    SELF_TRIGGER_MASK_REGISTERS,
    SELF_TRIGGER_MASK_ABI_REGISTER,
    SELF_TRIGGER_MASK_ABI_MAGIC,
    START_SOURCE_REGISTER,
)


class RecordingRegisterClient(FakeRegisterClient):
    def __init__(self) -> None:
        super().__init__()
        self.writes: list[tuple[int, int]] = []

    def write_register(self, address: int, value: int) -> None:
        self.writes.append((address, value))
        super().write_register(address, value)
        if address == ACQUISITION_ARM_REGISTER:
            self.registers[RUN_STATUS_REGISTER] = (
                1 | RUN_RECEIVER_READY | RUN_ARMED if value else 0
            )
        elif address == LOCAL_START_REGISTER and value & 1:
            self.registers[RUN_STATUS_REGISTER] = (
                2 | RUN_RECEIVER_READY | RUN_CAPTURE_PRIMED | RUN_ARMED | RUN_ACTIVE
            )


class FailingOpenClient(FakeRegisterClient):
    def open(self) -> None:
        raise RuntimeError("open failed")


class FailingCloseClient(FakeRegisterClient):
    def close(self) -> None:
        raise RuntimeError("close failed")


class ToggleReadFailureClient(RecordingRegisterClient):
    fail_reads = False

    def read_register(self, address: int) -> int:
        if self.fail_reads:
            raise TimeoutError("status timeout")
        return super().read_register(address)


class MissingDetailStatusClient(RecordingRegisterClient):
    def read_register(self, address: int) -> int:
        if address == CALIBRATION_DETAIL_STATUS_REGISTER:
            raise KeyError("register 0x5007 is unavailable")
        return super().read_register(address)


def make_board(client: FakeRegisterClient) -> SamidareBoard:
    client.registers.setdefault(CAPTURE_ABI_REGISTER, CAPTURE_ABI_MAGIC)
    return SamidareBoard(
        BoardMetadata(board_id="samidare-001", name="SAMIDARE", asic="SAMPA_v4", fpga="FPGA", firmware_version="unknown", board_type="samidare"),
        client,
        power_settle_time=0,
        reset_settle_time=0,
    )


def test_plugin_describes_samidare_board_type() -> None:
    board_plugin = plugin()
    assert board_plugin.board_type == "samidare"
    assert board_plugin.display_name == "SAMIDARE"


def test_parameters_load() -> None:
    parameters = load_parameters()
    assert parameters.generalParameters[0].name == "start_source"
    start_source = parameters.generalParameters[0]
    event_source = parameters.generalParameters[1]
    assert start_source.options == ["local", "gpio0", "mikumari"]
    assert event_source.options == ["gpio1", "mikumari", "self", "1khz"]
    threshold = next(parameter for parameter in parameters.generalParameters if parameter.name == "trigger_threshold")
    assert threshold.minimum == 0
    assert threshold.maximum == 1023
    assert parameters.channelParameters == []
    mask = parameters.groupParameters[0]
    assert mask.name == "self_trigger_mask"
    assert mask.type == "integer"
    assert mask.minimum == 0
    assert mask.maximum == 0xFFFFFFFF
    assert mask.defaultValue == 0xFFFFFFFF


def test_samidare_board_uses_injected_client() -> None:
    client = FakeRegisterClient()
    board = make_board(client)

    board.connect()
    assert client.is_open is True
    board.disconnect()
    assert client.is_open is False


def test_config_defaults_to_fakernet_unreliable_udp() -> None:
    config = SamidareConfig(board_id="samidare-001", name="SAMIDARE", host="192.0.2.1")
    assert config.port_base == 15
    assert config.reliable is False


def test_plugin_constructs_its_fakernet_client_and_udp_transport() -> None:
    board = create_board(
        SamidareConfig(
            board_id="samidare-001",
            name="SAMIDARE",
            host="192.0.2.1",
            reliable=True,
            reliable_channel=2,
        )
    )

    assert isinstance(board.client, FakernetRegisterClient)
    assert board.client.reliable is True
    assert isinstance(board.client.transport, UdpTransport)
    assert board.client.transport.host == "192.0.2.1"
    assert board.client.transport.port == 18


def test_connect_maps_client_errors_to_board_connection_error() -> None:
    board = make_board(FailingOpenClient())

    with pytest.raises(BoardConnectionError, match="open failed"):
        board.connect()

    status = board.get_status()
    assert status.connected is False
    assert status.acquiring is False


def test_disconnect_preserves_last_hardware_state_when_client_close_fails() -> None:
    client = FailingCloseClient()
    board = make_board(client)
    board.connect()
    board.acquiring = True

    with pytest.raises(BoardConnectionError, match="close failed"):
        board.disconnect()

    status = board.get_status()
    assert status.connected is False
    assert status.acquiring is True
    assert status.status_fresh is False


def test_disconnect_does_not_write_hardware_and_marks_status_stale() -> None:
    client = RecordingRegisterClient()
    client.registers[PON_REGISTER] = 0xB1
    client.registers[RUN_STATUS_REGISTER] = RUN_ARMED | RUN_ACTIVE
    board = make_board(client)
    board.connect()

    board.disconnect()

    status = board.get_status()
    assert client.writes == []
    assert status.connected is False
    assert status.powered is True
    assert status.acquiring is True
    assert status.status_fresh is False


def test_power_on_starts_calibration_without_waiting_for_ready() -> None:
    client = RecordingRegisterClient()
    client.registers[PON_REGISTER] = 0xB0
    client.registers[CALIBRATION_STATUS_REGISTER] = 2 << 1
    board = make_board(client)
    board.connect()

    board.power_on()

    assert client.writes == [
        (ACQUISITION_ARM_REGISTER, 0),
        (DELAY_ADJUST_INIT_REGISTER, 0),
        (PON_REGISTER, 0xB1),
        (SAMPA_RESET_REGISTER, SAMPA_RESET_REQUEST),
        (DELAY_ADJUST_INIT_REGISTER, 1),
    ]
    options = board.get_status().global_options
    assert options["calibration_ready"] is False
    assert options["calibration_state"] == "apply"


def test_status_refresh_reports_calibration_failure_after_power_on() -> None:
    client = RecordingRegisterClient()
    board = make_board(client)
    board.connect()

    board.power_on()
    client.registers[CALIBRATION_STATUS_REGISTER] = CALIBRATION_FAILED | (3 << 1)

    options = board.get_status().global_options
    assert options["calibration_ready"] is False
    assert options["calibration_failed"] is True
    assert options["calibration_state"] == "lock"


def test_status_refresh_reports_calibration_ready_after_power_on() -> None:
    client = RecordingRegisterClient()
    board = make_board(client)
    board.connect()

    board.power_on()
    client.registers[CALIBRATION_STATUS_REGISTER] = CALIBRATION_READY | (3 << 1)

    options = board.get_status().global_options
    assert options["calibration_ready"] is True
    assert options["calibration_failed"] is False
    assert options["calibration_state"] == "lock"


def test_status_decodes_calibration_debug_registers() -> None:
    client = RecordingRegisterClient()
    debug = (1 << 55) | (1 << 54) | (1 << 53) | (1 << 52) | (0xA << 48) | (0x5 << 44) | (0x3 << 40) | (2 << 38) | (1 << 37) | (1 << 36) | (0x12A << 27) | (0xABC << 15) | (0xD << 11) | 0x555
    failed = (1 << 15) | (1 << 18) | (1 << 39)
    receiver = 0xA | (0x5 << 4) | (0x2 << 8) | (0xC << 12) | (0x1 << 16)
    detail = 0x6 | (0x9 << 4) | (0xA << 8) | (1 << 12) | (1 << 13) | (1 << 14) | (1 << 15) | (1 << 16) | (1 << 17)
    client.registers[CALIBRATION_STATUS_REGISTER] = CALIBRATION_READY | (3 << 1)
    client.registers[CALIBRATION_DEBUG_LOW_REGISTER] = debug & 0xFFFFFFFF
    client.registers[CALIBRATION_DEBUG_HIGH_REGISTER] = debug >> 32
    client.registers[CALIBRATION_FAILED_LOW_REGISTER] = failed & 0xFFFFFFFF
    client.registers[CALIBRATION_FAILED_HIGH_REGISTER] = failed >> 32
    client.registers[RECEIVER_STATUS_REGISTER] = receiver
    client.registers[CALIBRATION_DETAIL_STATUS_REGISTER] = detail
    board = make_board(client)
    board.connect()

    options = board.get_status().global_options

    assert options["calibration_state"] == "lock"
    assert options["calibration_debug_start"] is True
    assert options["calibration_debug_idelay_ready"] is True
    assert options["calibration_done"] is True
    assert options["calibration_debug_failed"] is True
    assert options["calibration_debug_clock_failed_mask"] == "0xa"
    assert options["calibration_debug_locked_mask"] == "0x5"
    assert options["calibration_debug_sync_error_mask"] == "0x3"
    assert options["calibration_debug_state"] == "apply"
    assert options["calibration_sweep_done"] is True
    assert options["calibration_measure_valid"] is True
    assert options["calibration_sweep_tap_index"] == 0x12A
    assert options["calibration_lock_state"] == "0xabc"
    assert options["calibration_epoch_sync_debug_mask"] == "0xd"
    assert options["calibration_data_done_mask"] == "0x555"
    assert options["calibration_failed_lane_mask"] == "0x8000048000"
    assert options["calibration_failed_lanes"] == [15, 18, 39]
    assert options["calibration_failed_chip_bits"] == ["1:5", "1:8", "3:9"]
    assert options["receiver_locked_mask"] == "0xa"
    assert options["receiver_trigger_pending_mask"] == "0x5"
    assert options["receiver_sync_error_mask"] == "0x2"
    assert options["receiver_fifo_empty_mask"] == "0xc"
    assert options["receiver_fifo_full_mask"] == "0x1"
    assert options["calibration_detail_status_available"] is True
    assert options["calibration_detail_status_raw"] == "0x0003fa96"
    assert options["calibration_locked_mask"] == "0x6"
    assert options["calibration_sync_error_mask"] == "0x9"
    assert options["calibration_clock_failed_mask"] == "0xa"
    assert options["calibration_idelay_ready"] is True
    assert options["calibration_active"] is True
    assert options["calibration_trigger_enabled"] is True
    assert options["calibration_start"] is True
    assert options["calibration_terminal_valid"] is True
    assert options["calibration_terminal_failed"] is True


def test_status_allows_firmware_without_calibration_detail_status() -> None:
    client = MissingDetailStatusClient()
    board = make_board(client)

    board.connect()

    options = board.get_status().global_options
    assert options["calibration_detail_status_available"] is False
    assert options["calibration_detail_status_raw"] is None
    assert options["calibration_locked_mask"] is None
    assert options["calibration_terminal_valid"] is None
    assert options["calibration_terminal_failed"] is None


def test_status_refreshes_power_controls_and_acquisition_from_hardware() -> None:
    client = RecordingRegisterClient()
    board = make_board(client)
    board.connect()
    client.registers[PON_REGISTER] = 0x619149
    client.registers[RUN_STATUS_REGISTER] = RUN_ARMED | RUN_ACTIVE
    client.registers[EVENT_SOURCE_REGISTER] = 2

    status = board.get_status()

    assert status.status_fresh is True
    assert status.powered is True
    assert status.acquiring is True
    assert status.global_options["event_source"] == "self"
    assert status.global_options["trigger_threshold"] == 100
    assert status.global_options["clock_source"] == "gpio"


def test_status_decodes_mikumari_start_and_event_sources() -> None:
    client = RecordingRegisterClient()
    client.registers[START_SOURCE_REGISTER] = 2
    client.registers[EVENT_SOURCE_REGISTER] = 1
    board = make_board(client)
    board.connect()

    status = board.get_status()

    assert status.global_options["start_source"] == "mikumari"
    assert status.global_options["event_source"] == "mikumari"


def test_set_global_encodes_mikumari_start_and_event_sources() -> None:
    client = RecordingRegisterClient()
    client.registers[PON_REGISTER] = 0xB0
    board = make_board(client)
    board.connect()

    board.set_global({"start_source": "mikumari", "event_source": "mikumari"})

    assert client.writes[-2:] == [
        (START_SOURCE_REGISTER, 2),
        (EVENT_SOURCE_REGISTER, 1),
    ]


def test_failed_status_refresh_preserves_last_complete_snapshot() -> None:
    client = ToggleReadFailureClient()
    client.registers[PON_REGISTER] = 0xB1
    client.registers[RUN_STATUS_REGISTER] = RUN_ARMED | RUN_ACTIVE
    board = make_board(client)
    board.connect()
    client.fail_reads = True

    status = board.get_status()

    assert status.status_fresh is False
    assert status.powered is True
    assert status.acquiring is True
    assert status.global_options["status_error"] == "status timeout"


def test_set_global_updates_pon_register() -> None:
    client = RecordingRegisterClient()
    client.registers[PON_REGISTER] = 0xB0
    client.registers[CALIBRATION_STATUS_REGISTER] = CALIBRATION_READY
    board = make_board(client)
    board.connect()
    board.power_on()

    board.set_global({"event_source": "self", "trigger_threshold": 100, "samples": 64})

    assert client.writes[-1] == (EVENT_SOURCE_REGISTER, 2)
    assert board.get_status().global_options["event_source"] == "self"


def test_set_global_rejects_invalid_values() -> None:
    client = RecordingRegisterClient()
    board = make_board(client)
    board.connect()

    with pytest.raises(InvalidParameterError, match="gain"):
        board.set_global({"gain": 4})

    assert client.writes == []


def test_set_global_rejects_clock_change_while_powered() -> None:
    client = RecordingRegisterClient()
    client.registers[PON_REGISTER] = 0xB1
    board = make_board(client)
    board.connect()

    with pytest.raises(InvalidParameterError, match="powered off"):
        board.set_global({"clock_source": "mikumari"})

    assert client.writes == []


def test_set_global_allows_clock_change_while_powered_off() -> None:
    client = RecordingRegisterClient()
    client.registers[PON_REGISTER] = 0xB0
    board = make_board(client)
    board.connect()

    board.set_global({"clock_source": "mikumari"})

    assert client.writes == [
        (PON_REGISTER, 0x8000B0),
        (START_SOURCE_REGISTER, 0),
        (EVENT_SOURCE_REGISTER, 0),
    ]


def test_arm_acquisition_requires_power() -> None:
    client = RecordingRegisterClient()
    board = make_board(client)
    board.connect()

    with pytest.raises(BoardNotPoweredError):
        board.arm_acquisition()


def test_arm_local_start_and_stop_are_separate_operations() -> None:
    client = RecordingRegisterClient()
    client.registers[CALIBRATION_STATUS_REGISTER] = CALIBRATION_READY
    board = make_board(client)
    board.connect()
    board.power_on()
    client.writes.clear()

    board.arm_acquisition()
    assert (ACQUISITION_ARM_REGISTER, 1) in client.writes
    assert (LOCAL_START_REGISTER, 1) not in client.writes
    board.start_acquisition()
    with pytest.raises(BoardAlreadyAcquiringError):
        board.start_acquisition()
    board.stop_acquisition()
    with pytest.raises(BoardNotAcquiringError):
        board.stop_acquisition()

    assert client.writes == [
        (START_SOURCE_REGISTER, 0),
        (EVENT_SOURCE_REGISTER, 0),
        (ACQUISITION_ARM_REGISTER, 1),
        (LOCAL_START_REGISTER, 1),
        (ACQUISITION_ARM_REGISTER, 0),
    ]


def make_mask_board(client: RecordingRegisterClient) -> SamidareBoard:
    client.registers[SELF_TRIGGER_MASK_ABI_REGISTER] = SELF_TRIGGER_MASK_ABI_MAGIC
    for address in SELF_TRIGGER_MASK_REGISTERS:
        client.registers[address] = 0xFFFFFFFF
    board = make_board(client)
    board.connect()
    return board


@pytest.mark.parametrize("chip", range(4))
@pytest.mark.parametrize("mask", [0, 1, 0x80000000, 0xFFFFFFFF])
def test_group_mask_writes_full_chip_register(chip: int, mask: int) -> None:
    client = RecordingRegisterClient()
    board = make_mask_board(client)
    client.registers[RUN_STATUS_REGISTER] = RUN_ARMED | RUN_ACTIVE

    board.set_group(str(chip), {"self_trigger_mask": mask})

    assert client.writes == [(SELF_TRIGGER_MASK_REGISTERS[chip], mask)]
    status = board.get_status()
    assert status.acquiring
    assert status.global_options["self_trigger_mask_available"] is True
    assert status.group_options == {
        str(n): {"self_trigger_mask": mask if n == chip else 0xFFFFFFFF}
        for n in range(4)
    }
    assert status.channel_options == {}


@pytest.mark.parametrize("chip,options", [
    ("4", {"self_trigger_mask": 0}),
    ("-1", {"self_trigger_mask": 0}),
    ("01", {"self_trigger_mask": 0}),
    ("sampa0", {"self_trigger_mask": 0}),
    ("0", {"self_trigger_mask": -1}),
    ("0", {"self_trigger_mask": 0x100000000}),
    ("0", {"self_trigger_mask": True}),
    ("0", {"self_trigger_mask": 1.0}),
    ("0", {"self_trigger_mask": "0xFFFFFFFF"}),
    ("0", {"self_trigger_mask": 0, "unknown": 1}),
])
def test_group_mask_rejects_invalid_requests_without_writes(chip, options) -> None:
    client = RecordingRegisterClient()
    board = make_mask_board(client)
    with pytest.raises(InvalidParameterError):
        board.set_group(chip, options)
    assert client.writes == []


@pytest.mark.parametrize("identifier", [0, 0x544D0002])
def test_old_or_unknown_mask_interface_is_unavailable(identifier: int) -> None:
    client = RecordingRegisterClient()
    client.registers[SELF_TRIGGER_MASK_ABI_REGISTER] = identifier
    board = make_board(client)
    board.connect()
    status = board.get_status()
    assert status.status_fresh
    assert status.group_options == {}
    assert status.global_options["self_trigger_mask_available"] is False
    with pytest.raises(InvalidParameterError, match="trigger-mask interface"):
        board.set_group("0", {"self_trigger_mask": 0})
    assert client.writes == []


def test_missing_mask_identifier_preserves_legacy_controls() -> None:
    class MissingMaskClient(RecordingRegisterClient):
        def read_register(self, address: int) -> int:
            if address == SELF_TRIGGER_MASK_ABI_REGISTER:
                raise TimeoutError("register absent")
            return super().read_register(address)

    client = MissingMaskClient()
    board = make_board(client)
    board.connect()
    board.set_global({"trigger_threshold": 123})
    assert board.get_status().global_options["trigger_threshold"] == 123
    assert board.get_status().group_options == {}


def test_mask_status_observes_external_writes_and_preserves_complete_snapshot_on_failure() -> None:
    class MaskReadClient(RecordingRegisterClient):
        fail_address: int | None = None

        def read_register(self, address: int) -> int:
            if address == self.fail_address:
                raise TimeoutError("mask read timeout")
            return super().read_register(address)

    client = MaskReadClient()
    board = make_mask_board(client)
    client.registers[SELF_TRIGGER_MASK_REGISTERS[2]] = 15
    assert board.get_status().group_options["2"]["self_trigger_mask"] == 15
    client.registers[SELF_TRIGGER_MASK_REGISTERS[0]] = 0
    client.fail_address = SELF_TRIGGER_MASK_REGISTERS[3]
    status = board.get_status()
    assert not status.status_fresh
    assert status.group_options["0"]["self_trigger_mask"] == 0xFFFFFFFF
    assert status.group_options["2"]["self_trigger_mask"] == 15
    assert status.global_options["status_error"] == "mask read timeout"
    with pytest.raises(BoardConnectionError, match="mask read timeout"):
        board.set_group("0", {"self_trigger_mask": 0})
    assert client.writes == []
    assert not board.status_fresh
    client.fail_address = SELF_TRIGGER_MASK_ABI_REGISTER
    assert not board.get_status().status_fresh
    client.fail_address = None
    assert board.get_status().group_options["0"]["self_trigger_mask"] == 0


def test_mask_write_failure_does_not_claim_requested_value() -> None:
    class MaskWriteClient(RecordingRegisterClient):
        def write_register(self, address: int, value: int) -> None:
            if address in SELF_TRIGGER_MASK_REGISTERS:
                raise TimeoutError("mask write timeout")
            super().write_register(address, value)

    board = make_mask_board(MaskWriteClient())
    with pytest.raises(BoardConnectionError, match="mask write timeout"):
        board.set_group("0", {"self_trigger_mask": 0})
    assert not board.status_fresh
    assert board.group_options["0"]["self_trigger_mask"] == 0xFFFFFFFF


def test_connect_power_and_arm_do_not_write_masks() -> None:
    client = RecordingRegisterClient()
    board = make_mask_board(client)
    board.power_on()
    board.arm_acquisition()
    assert all(address not in SELF_TRIGGER_MASK_REGISTERS for address, _ in client.writes)


@pytest.mark.parametrize("start_source", ["gpio0", "mikumari"])
def test_start_requires_local_source(start_source: str) -> None:
    client = RecordingRegisterClient()
    client.registers[CALIBRATION_STATUS_REGISTER] = CALIBRATION_READY
    board = make_board(client)
    board.connect()
    board.power_on()
    board.set_global({"start_source": start_source})
    board.arm_acquisition()

    with pytest.raises(InvalidParameterError, match="start_source='local'"):
        board.start_acquisition()

    assert (LOCAL_START_REGISTER, 1) not in client.writes
