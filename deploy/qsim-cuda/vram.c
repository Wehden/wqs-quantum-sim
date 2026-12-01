/* Capture device allocation and release events from this CUDA process. */
#include <cupti.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>

struct allocation_event {
    uint64_t timestamp, address, bytes;
    uint32_t context, is_release;
};

static struct allocation_event events[4096];
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static size_t count;
static int incomplete;

static void CUPTIAPI request_buffer(uint8_t **buffer, size_t *size, size_t *records)
{
    *size = 65536;
    *buffer = malloc(*size);
    if (!*buffer)
        *size = 0;
    *records = 0;
}

static void CUPTIAPI complete_buffer(CUcontext context, uint32_t stream,
                                    uint8_t *buffer, size_t size, size_t valid)
{
    CUpti_Activity *activity = NULL;
    CUptiResult status = CUPTI_ERROR_MAX_LIMIT_REACHED;
    size_t dropped;

    pthread_mutex_lock(&lock);
    if (cuptiActivityGetNumDroppedRecords(context, stream, &dropped) != CUPTI_SUCCESS || dropped)
        incomplete = 1;
    if (valid) {
        while ((status = cuptiActivityGetNextRecord(buffer, valid, &activity)) == CUPTI_SUCCESS) {
            if (activity->kind != CUPTI_ACTIVITY_KIND_MEMORY2)
                continue;
            const CUpti_ActivityMemory4 *memory = (const CUpti_ActivityMemory4 *)activity;
            if (memory->memoryKind != CUPTI_ACTIVITY_MEMORY_KIND_DEVICE &&
                memory->memoryKind != CUPTI_ACTIVITY_MEMORY_KIND_ARRAY)
                continue;
            if (memory->memoryOperationType != CUPTI_ACTIVITY_MEMORY_OPERATION_TYPE_ALLOCATION &&
                memory->memoryOperationType != CUPTI_ACTIVITY_MEMORY_OPERATION_TYPE_RELEASE) {
                incomplete = 1;
                continue;
            }
            if (count == sizeof(events) / sizeof(events[0])) {
                incomplete = 1;
                break;
            }
            events[count++] = (struct allocation_event) {
                memory->timestamp, memory->address, memory->bytes, memory->contextId,
                memory->memoryOperationType == CUPTI_ACTIVITY_MEMORY_OPERATION_TYPE_RELEASE
            };
        }
    }
    if (status != CUPTI_ERROR_MAX_LIMIT_REACHED)
        incomplete = 1;
    pthread_mutex_unlock(&lock);
    free(buffer);
}

int wqs_vram_start(void)
{
    return cuptiActivityRegisterCallbacks(request_buffer, complete_buffer) == CUPTI_SUCCESS &&
           cuptiActivityEnable(CUPTI_ACTIVITY_KIND_MEMORY2) == CUPTI_SUCCESS;
}

int wqs_vram_finish(const struct allocation_event **out)
{
    if (cuptiActivityDisable(CUPTI_ACTIVITY_KIND_MEMORY2) != CUPTI_SUCCESS ||
        cuptiActivityFlushAll(0) != CUPTI_SUCCESS)
        return -1;
    pthread_mutex_lock(&lock);
    const int result = incomplete ? -1 : (int)count;
    *out = events;
    pthread_mutex_unlock(&lock);
    return result;
}
