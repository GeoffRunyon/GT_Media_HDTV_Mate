#pragma once
/*
 * Phase 5B AVStream / BDA Kernel Driver Interface Definitions (Scaffold)
 * Requires Windows Driver Kit (WDK) km\ headers to compile.
 */

#ifdef _KERNEL_MODE
#include <wdm.h>
#include <windef.h>
#include <ks.h>
#include <ksmedia.h>
#include <bdatypes.h>
#include <bdamedia.h>
#else
#include <stdint.h>
#endif

// Device IOCTL interface shared with user-mode bridge helper
#define GTMEDIA_BDA_DEVICE_TYPE 0x823E
#define IOCTL_GTMEDIA_SET_TUNE_REQ   CTL_CODE(GTMEDIA_BDA_DEVICE_TYPE, 0x801, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define IOCTL_GTMEDIA_GET_STATUS     CTL_CODE(GTMEDIA_BDA_DEVICE_TYPE, 0x802, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define IOCTL_GTMEDIA_PUSH_TS_PACKET CTL_CODE(GTMEDIA_BDA_DEVICE_TYPE, 0x803, METHOD_IN_DIRECT, FILE_ANY_ACCESS)
#define IOCTL_GTMEDIA_POLL_COMMAND   CTL_CODE(GTMEDIA_BDA_DEVICE_TYPE, 0x804, METHOD_BUFFERED, FILE_ANY_ACCESS)

typedef struct _GTMEDIA_BDA_TUNE_REQ {
    uint32_t frequency_hz;   // ATSC 1.0 8-VSB center frequency (e.g. 575000000 for RF 31)
    uint32_t modulation;     // 0 = 8-VSB
    uint32_t bandwidth_khz;  // 6000
} GTMEDIA_BDA_TUNE_REQ;

typedef struct _GTMEDIA_BDA_SIGNAL_STATUS {
    uint8_t  locked;
    uint8_t  present;
    int32_t  strength_dbm_x100; // e.g. -5686 -> -56.86 dBm
    int32_t  snr_db_x100;       // e.g. 2450 -> 24.50 dB
    uint32_t quality_pct;       // 0..100
} GTMEDIA_BDA_SIGNAL_STATUS;

// Filter/pin GUIDs to register under KSCATEGORY_BDA_NETWORK_TUNER & KSCATEGORY_BDA_RECEIVER_COMPONENT
// {E7B42D31-51E7-4A89-9D82-8A13F9C02001}
// {E7B42D31-51E7-4A89-9D82-8A13F9C02002}
//
// Required AVStream/BDA handlers to implement in WDK .vcxproj:
//   - BDA_Tuner_SetFrequency   (KSPROPSETID_BdaFrequencyFilter / KSPROPERTY_BDA_RF_TUNER_FREQUENCY)
//   - BDA_Tuner_SetModulation  (KSPROPSETID_BdaDigitalDemodulator / KSPROPERTY_BDA_MODULATION_TYPE)
//   - BDA_Tuner_GetSignalStats (KSPROPSETID_BdaSignalStats)
//   - BDA_Tuner_CommitChanges  (KSMETHODSETID_BdaChangeSync -> sends IOCTL_GTMEDIA_POLL_COMMAND reply)
//   - BDA_Capture_Process      (copies 188-byte TS buffers pushed via IOCTL_GTMEDIA_PUSH_TS_PACKET)
