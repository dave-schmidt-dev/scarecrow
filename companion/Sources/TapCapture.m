#import "TapCapture.h"
#import <CoreAudio/CoreAudio.h>
#import <CoreAudio/AudioHardwareTapping.h>
#import <CoreAudio/CATapDescription.h>
#import <Foundation/Foundation.h>

typedef struct {
    AudioStreamBasicDescription format;
    uint64_t samples;
    double sumSquares;
} TapAccumulator;

static OSStatus CollectTapFrames(AudioObjectID device, const AudioTimeStamp *now,
                                 const AudioBufferList *input, const AudioTimeStamp *inputTime,
                                 AudioBufferList *output, const AudioTimeStamp *outputTime,
                                 void *clientData) {
    (void)device; (void)now; (void)inputTime; (void)output; (void)outputTime;
    TapAccumulator *accumulator = clientData;
    if (input == NULL || accumulator->format.mBytesPerFrame == 0) return noErr;

    const AudioStreamBasicDescription format = accumulator->format;
    const BOOL isFloat = (format.mFormatFlags & kAudioFormatFlagIsFloat) != 0;
    const BOOL isSignedInteger = (format.mFormatFlags & kAudioFormatFlagIsSignedInteger) != 0;
    for (UInt32 index = 0; index < input->mNumberBuffers; index++) {
        const AudioBuffer buffer = input->mBuffers[index];
        if (buffer.mData == NULL) continue;
        const UInt32 count = buffer.mDataByteSize / format.mBytesPerFrame;
        const UInt32 sampleCount = count * MAX(buffer.mNumberChannels, 1);
        if (isFloat && format.mBitsPerChannel == 32) {
            const float *values = buffer.mData;
            for (UInt32 sample = 0; sample < sampleCount; sample++) {
                const double value = values[sample];
                accumulator->sumSquares += value * value;
            }
            accumulator->samples += sampleCount;
        } else if (isSignedInteger && format.mBitsPerChannel == 16) {
            const int16_t *values = buffer.mData;
            for (UInt32 sample = 0; sample < sampleCount; sample++) {
                const double value = (double)values[sample] / INT16_MAX;
                accumulator->sumSquares += value * value;
            }
            accumulator->samples += sampleCount;
        }
    }
    return noErr;
}

static OSStatus ReadInputFormat(AudioObjectID device, AudioStreamBasicDescription *format) {
    AudioObjectPropertyAddress address = {
        kAudioDevicePropertyStreamFormat, kAudioDevicePropertyScopeInput, kAudioObjectPropertyElementMain,
    };
    UInt32 size = sizeof(*format);
    return AudioObjectGetPropertyData(device, &address, 0, NULL, &size, format);
}

int32_t ScarecrowTapCapture(double seconds, uint64_t *frames, double *rms) {
    if (frames != NULL) *frames = 0;
    if (rms != NULL) *rms = 0;
    if (@available(macOS 14.2, *)) {
        CATapDescription *description = [[CATapDescription alloc] initStereoGlobalTapButExcludeProcesses:@[]];
        description.name = @"Scarecrow TCC Spike";
        AudioObjectID tap = kAudioObjectUnknown;
        AudioObjectID aggregate = kAudioObjectUnknown;
        AudioDeviceIOProcID ioProc = NULL;
        OSStatus status = AudioHardwareCreateProcessTap(description, &tap);
        if (status != noErr) return status;

        NSString *suffix = NSUUID.UUID.UUIDString;
        NSDictionary *tapEntry = @{
            @(kAudioSubTapUIDKey): description.UUID.UUIDString,
            @(kAudioSubTapDriftCompensationKey): @YES,
        };
        NSDictionary *aggregateDescription = @{
            @(kAudioAggregateDeviceUIDKey): [@"dev.zdelta.scarecrow.companion.tap." stringByAppendingString:suffix],
            @(kAudioAggregateDeviceNameKey): [@"Scarecrow TCC Tap " stringByAppendingString:suffix],
            @(kAudioAggregateDeviceIsPrivateKey): @YES,
            @(kAudioAggregateDeviceTapListKey): @[tapEntry],
        };
        status = AudioHardwareCreateAggregateDevice((__bridge CFDictionaryRef)aggregateDescription, &aggregate);
        if (status != noErr) { AudioHardwareDestroyProcessTap(tap); return status; }

        TapAccumulator accumulator = {0};
        status = ReadInputFormat(aggregate, &accumulator.format);
        if (status == noErr) status = AudioDeviceCreateIOProcID(aggregate, CollectTapFrames, &accumulator, &ioProc);
        if (status == noErr) status = AudioDeviceStart(aggregate, ioProc);
        if (status == noErr) {
            [NSThread sleepForTimeInterval:MAX(0.05, MIN(seconds, 2.0))];
            status = AudioDeviceStop(aggregate, ioProc);
        }
        if (ioProc != NULL) AudioDeviceDestroyIOProcID(aggregate, ioProc);
        AudioHardwareDestroyAggregateDevice(aggregate);
        AudioHardwareDestroyProcessTap(tap);
        if (frames != NULL) *frames = accumulator.samples;
        if (rms != NULL && accumulator.samples != 0) *rms = sqrt(accumulator.sumSquares / accumulator.samples);
        return status;
    }
    return kAudioHardwareUnsupportedOperationError;
}
