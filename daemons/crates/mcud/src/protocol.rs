//! Binary wire protocol for `/run/vamos/mcud.sock` and packed Panda health structs.
#![allow(dead_code)]

pub const PROTOCOL_VERSION: u16 = 1;

// Request/response opcodes (carried in vamos_ipc::FrameHeader.opcode)
pub const OP_HELLO: u16 = 0x0001;
pub const OP_CONTROL_WRITE: u16 = 0x0002;
pub const OP_CONTROL_READ: u16 = 0x0003;
pub const OP_BULK_WRITE: u16 = 0x0004;
pub const OP_BULK_READ: u16 = 0x0005;
pub const OP_GET_HEALTH: u16 = 0x0010;
pub const OP_SET_OS_FAN: u16 = 0x0011;

// Panda USB/SPI control request IDs (from panda/board/main_comms.h)
pub const REQ_SET_IR_PWR: u8 = 0xB0;
pub const REQ_SET_FAN_SPEED: u8 = 0xB1;
pub const REQ_GET_FAN_SPEED: u8 = 0xB2;
pub const REQ_SERIAL_READ: u8 = 0xB6;
pub const REQ_HW_TYPE: u8 = 0xC1;
pub const REQ_CAN_HEALTH: u8 = 0xC2;
pub const REQ_MCU_UID: u8 = 0xC3;
pub const REQ_DEBUG_RELAY: u8 = 0xC5;
pub const REQ_ENTER_BOOTLOADER: u8 = 0xD1;
pub const REQ_GET_HEALTH: u8 = 0xD2;
pub const REQ_FW_SIG_1: u8 = 0xD3;
pub const REQ_FW_SIG_2: u8 = 0xD4;
pub const REQ_GET_VERSION: u8 = 0xD6;
pub const REQ_RESET_ST: u8 = 0xD8;
pub const REQ_SET_OBD_MUX: u8 = 0xDB;
pub const REQ_SET_SAFETY_MODE: u8 = 0xDC;
pub const REQ_GET_VERSIONS: u8 = 0xDD;
pub const REQ_SET_ALT_EXP: u8 = 0xDF;
pub const REQ_SET_LOOPBACK: u8 = 0xE5;
pub const REQ_SET_POWER_SAVING: u8 = 0xE7;
pub const REQ_SET_CAN_FD_AUTO: u8 = 0xE8;
pub const REQ_HEARTBEAT: u8 = 0xF3;

pub const EP_CONTROL: u8 = 0;
pub const EP_CAN_RX: u8 = 1;
pub const EP_FLASH: u8 = 2;
pub const EP_CAN_TX: u8 = 3;
pub const EP_INFO: u8 = 0xF0;

pub const SAFETY_SILENT: u16 = 0;
pub const SAFETY_NOOUTPUT: u16 = 17;

pub const HEALTH_FLAG_IGNITION_LINE: u16 = 1 << 0;
pub const HEALTH_FLAG_IGNITION_CAN: u16 = 1 << 1;
pub const HEALTH_FLAG_CONTROLS_ALLOWED: u16 = 1 << 2;
pub const HEALTH_FLAG_POWER_SAVE_ENABLED: u16 = 1 << 3;
pub const HEALTH_FLAG_HEARTBEAT_LOST: u16 = 1 << 4;

/// Exact packed `health_t` layout from `panda/board/health.h` (49 bytes).
#[repr(C, packed)]
#[derive(Debug, Clone, Copy, Default)]
pub struct PandaHealthRaw {
    pub uptime_pkt: u32,
    pub voltage_pkt: u16,
    pub current_pkt: u16,
    pub safety_tx_blocked_pkt: u32,
    pub safety_rx_invalid_pkt: u32,
    pub tx_buffer_overflow_pkt: u32,
    pub rx_buffer_overflow_pkt: u32,
    pub faults_pkt: u32,
    pub flags_pkt: u16,
    pub car_harness_status_pkt: u8,
    pub safety_mode_pkt: u8,
    pub safety_param_pkt: u16,
    pub fault_status_pkt: u8,
    pub alternative_experience_pkt: u16,
    pub interrupt_load_pkt: u8,
    pub fan_power: u8,
    pub spi_error_count_pkt: u16,
    pub sbu1_voltage_mv: u16,
    pub sbu2_voltage_mv: u16,
    pub sound_output_level_pkt: u16,
    pub temperature_pkt: u8,
}

const _: () = assert!(std::mem::size_of::<PandaHealthRaw>() == 48);

/// Fixed-size naturally aligned binary health summary returned by `OP_GET_HEALTH` (48 bytes).
#[repr(C)]
#[derive(Debug, Clone, Copy, Default)]
pub struct McudHealthReply {
    pub sample_mono_ms: u64,
    pub status: i32,
    pub uptime_s: u32,
    pub voltage_mv: u32,
    pub current_ma: u32,
    pub faults: u32,
    pub flags: u16,
    pub safety_mode: u16,
    pub safety_param: u16,
    pub fan_rpm: u16,
    pub sbu1_mv: u16,
    pub sbu2_mv: u16,
    pub fan_pct: u8,
    pub os_fan_pct: u8,
    pub stack_fan_pct: u8,
    pub temperature_c: u8,
    pub hw_type: u8,
    pub stack_connected: u8,
    pub stack_engaged: u8,
    pub _pad: u8,
}

const _: () = assert!(std::mem::size_of::<McudHealthReply>() == 48);

impl McudHealthReply {
    pub fn to_bytes(&self) -> [u8; std::mem::size_of::<Self>()] {
        unsafe { std::mem::transmute_copy(self) }
    }
}

/// Requests that unprivileged stacks are forbidden from sending directly to Panda.
/// Stacks cannot enter bootloader/softloader or reset the MCU (VamOS owns firmware),
/// while `0xDC` (`set_safety_mode`, including `SAFETY_ALLOUTPUT`) remains allowed.
pub fn is_blocked_control_write(req: u8) -> bool {
    matches!(req, REQ_ENTER_BOOTLOADER | REQ_RESET_ST)
}

/// Bulk endpoints blocked from stacks (endpoint 2 is the bootstub flasher).
pub fn is_blocked_bulk_write(endpoint: u8) -> bool {
    endpoint == EP_FLASH
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn policy_blocks_flash_and_reset_allows_safety() {
        assert!(is_blocked_control_write(REQ_ENTER_BOOTLOADER));
        assert!(is_blocked_control_write(REQ_RESET_ST));
        assert!(is_blocked_bulk_write(EP_FLASH));
        assert!(!is_blocked_control_write(REQ_SET_SAFETY_MODE));
        assert!(!is_blocked_control_write(REQ_HEARTBEAT));
        assert!(!is_blocked_control_write(REQ_SET_FAN_SPEED));
        assert!(!is_blocked_bulk_write(EP_CAN_TX));
    }

    #[test]
    fn health_raw_size_matches_c_struct() {
        assert_eq!(std::mem::size_of::<PandaHealthRaw>(), 48);
    }
}
