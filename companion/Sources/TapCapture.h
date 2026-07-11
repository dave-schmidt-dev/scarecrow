#import <stdint.h>

/// Captures bounded process-tap input through a private aggregate device.
/// Returns an OSStatus (0 only when the capture pipeline completed).
int32_t ScarecrowTapCapture(double seconds, uint64_t *frames, double *rms);
