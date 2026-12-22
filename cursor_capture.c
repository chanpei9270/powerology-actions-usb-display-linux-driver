/* Read a Mutter screen cast node and write raw BGRx frames, with the pointer
 * drawn in, to stdout.
 *
 * Mutter reports pointer-only movement as buffers that carry cursor metadata
 * but no picture. GStreamer's pipewiresrc drops those, which freezes the
 * pointer; here they redraw the pointer over the last picture instead.
 *
 * usage: cursor_capture NODE WIDTH HEIGHT FPS
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <time.h>
#include <unistd.h>

#include <pipewire/pipewire.h>
#include <spa/param/video/format-utils.h>

#define MAX_CURSOR 384
#define CURSOR_META_SIZE(w, h) (sizeof(struct spa_meta_cursor) + \
                                sizeof(struct spa_meta_bitmap) + (w) * (h) * 4)
#define IDLE_NS 100000000L      /* resend a still picture this often */

static struct pw_main_loop *loop;
static struct pw_stream *stream;
static int width, height, fps, exit_code;

/* Everything below is shared with the writer thread. */
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed;
static uint8_t *picture;
static uint32_t sprite[MAX_CURSOR * MAX_CURSOR];
static int sprite_w, sprite_h, hot_x, hot_y, cur_x, cur_y;
static bool have_picture, cursor_on, dirty;

static void read_cursor(const struct spa_meta *meta)
{
    const struct spa_meta_cursor *c = meta->data;

    if (meta->size < sizeof(*c))
        return;
    if (c->id == 0) {           /* the pointer is hidden or on another monitor */
        dirty |= cursor_on;
        cursor_on = false;
        return;
    }
    if (!cursor_on || cur_x != c->position.x || cur_y != c->position.y)
        dirty = true;
    cursor_on = true;
    cur_x = c->position.x;
    cur_y = c->position.y;
    if (!c->bitmap_offset ||
        (size_t)c->bitmap_offset + sizeof(struct spa_meta_bitmap) > meta->size)
        return;

    const struct spa_meta_bitmap *b = SPA_PTROFF(c, c->bitmap_offset, void);
    size_t w = b->size.width, h = b->size.height;

    dirty = true;
    sprite_w = sprite_h = 0;
    if (!w || !h || w > MAX_CURSOR || h > MAX_CURSOR ||
        b->format != SPA_VIDEO_FORMAT_RGBA || b->stride < (int32_t)(w * 4) ||
        (size_t)c->bitmap_offset + b->offset + (size_t)b->stride * h > meta->size)
        return;
    for (size_t y = 0; y < h; y++)
        memcpy(sprite + y * w, SPA_PTROFF(b, b->offset + y * b->stride, void), w * 4);
    sprite_w = w;
    sprite_h = h;
    hot_x = c->hotspot.x;
    hot_y = c->hotspot.y;
}

static void on_process(void *data)
{
    struct pw_buffer *pb;

    while ((pb = pw_stream_dequeue_buffer(stream))) {
        struct spa_buffer *buf = pb->buffer;
        struct spa_data *d = &buf->datas[0];
        size_t row = (size_t)width * 4;

        pthread_mutex_lock(&lock);
        if (d->data && d->chunk->size && !(d->chunk->flags & SPA_CHUNK_FLAG_CORRUPTED)) {
            size_t stride = d->chunk->stride > 0 ? (size_t)d->chunk->stride : row;
            if (stride >= row &&
                d->chunk->offset + stride * (height - 1) + row <= d->maxsize) {
                const uint8_t *src = SPA_PTROFF(d->data, d->chunk->offset, void);
                for (int y = 0; y < height; y++)
                    memcpy(picture + y * row, src + y * stride, row);
                have_picture = dirty = true;
            }
        }
        struct spa_meta *meta = spa_buffer_find_meta(buf, SPA_META_Cursor);
        if (meta)
            read_cursor(meta);
        if (dirty)
            pthread_cond_signal(&changed);
        pthread_mutex_unlock(&lock);
        pw_stream_queue_buffer(stream, pb);
    }
}

static void draw_cursor(uint8_t *frame)
{
    int left = cur_x - hot_x, top = cur_y - hot_y;

    for (int y = SPA_MAX(0, -top); y < sprite_h && top + y < height; y++) {
        for (int x = SPA_MAX(0, -left); x < sprite_w && left + x < width; x++) {
            const uint8_t *s = (uint8_t *)&sprite[y * sprite_w + x];    /* premultiplied RGBA */
            uint8_t *d = frame + ((size_t)(top + y) * width + left + x) * 4;
            int keep = 255 - s[3];
            for (int i = 0; i < 3; i++)
                d[i] = SPA_MIN(255, s[2 - i] + (d[i] * keep + 127) / 255);
        }
    }
}

static void add_ns(struct timespec *t, long ns)
{
    t->tv_nsec += ns;
    if (t->tv_nsec >= 1000000000L) {
        t->tv_nsec -= 1000000000L;
        t->tv_sec++;
    }
}

/* Changes that arrive while a write blocks collapse into one newer frame, so
 * a slow reader lowers the frame rate instead of building up delay. */
static void *writer(void *data)
{
    size_t size = (size_t)width * height * 4;
    uint8_t *frame = malloc(size);
    struct timespec next, idle;

    if (!frame)
        exit(1);
    for (;;) {
        clock_gettime(CLOCK_MONOTONIC, &next);
        idle = next;
        add_ns(&next, 1000000000L / fps);
        add_ns(&idle, IDLE_NS);

        pthread_mutex_lock(&lock);
        while (!have_picture)
            pthread_cond_wait(&changed, &lock);
        while (!dirty)
            if (pthread_cond_timedwait(&changed, &lock, &idle) == ETIMEDOUT)
                break;
        memcpy(frame, picture, size);
        if (cursor_on)
            draw_cursor(frame);
        dirty = false;
        pthread_mutex_unlock(&lock);

        for (size_t done = 0; done < size;) {
            ssize_t n = write(STDOUT_FILENO, frame + done, size - done);
            if (n < 0 && errno == EINTR)
                continue;
            if (n <= 0)
                exit(0);        /* the reader is gone */
            done += n;
        }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);
    }
    return NULL;
}

static void on_param_changed(void *data, uint32_t id, const struct spa_pod *param)
{
    struct spa_video_info_raw info = { 0 };
    uint8_t mem[1024];
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(mem, sizeof(mem));
    const struct spa_pod *params[2];

    if (!param || id != SPA_PARAM_Format)
        return;
    if (spa_format_video_raw_parse(param, &info) < 0 ||
        (int)info.size.width != width || (int)info.size.height != height) {
        fprintf(stderr, "cursor_capture: unexpected size %ux%u\n",
                info.size.width, info.size.height);
        exit_code = 1;
        pw_main_loop_quit(loop);
        return;
    }
    params[0] = spa_pod_builder_add_object(&b,
        SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers,
        SPA_PARAM_BUFFERS_dataType, SPA_POD_CHOICE_FLAGS_Int(
            (1 << SPA_DATA_MemFd) | (1 << SPA_DATA_MemPtr)));
    params[1] = spa_pod_builder_add_object(&b,
        SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,
        SPA_PARAM_META_type, SPA_POD_Id(SPA_META_Cursor),
        SPA_PARAM_META_size, SPA_POD_CHOICE_RANGE_Int(
            CURSOR_META_SIZE(64, 64), CURSOR_META_SIZE(1, 1),
            CURSOR_META_SIZE(MAX_CURSOR, MAX_CURSOR)));
    pw_stream_update_params(stream, params, 2);
}

static void on_state_changed(void *data, enum pw_stream_state old,
                             enum pw_stream_state state, const char *error)
{
    if (state == PW_STREAM_STATE_ERROR || state == PW_STREAM_STATE_UNCONNECTED) {
        fprintf(stderr, "cursor_capture: stream ended%s%s\n",
                error ? ": " : "", error ? error : "");
        exit_code = 1;
        pw_main_loop_quit(loop);
    }
}

static const struct pw_stream_events events = {
    PW_VERSION_STREAM_EVENTS,
    .state_changed = on_state_changed,
    .param_changed = on_param_changed,
    .process = on_process,
};

static void on_signal(void *data, int sig)
{
    pw_main_loop_quit(loop);
}

int main(int argc, char **argv)
{
    uint8_t mem[1024];
    struct spa_pod_builder b = SPA_POD_BUILDER_INIT(mem, sizeof(mem));
    const struct spa_pod *params[1];
    pthread_condattr_t attr;
    pthread_t thread;
    pid_t parent = getppid();

    if (argc != 5 || (width = atoi(argv[2])) < 16 || width > 8192 ||
        (height = atoi(argv[3])) < 16 || height > 8192 ||
        (fps = atoi(argv[4])) < 1 || fps > 240) {
        fprintf(stderr, "usage: cursor_capture NODE WIDTH HEIGHT FPS\n");
        return 2;
    }
    /* Never outlive the driver. */
    prctl(PR_SET_PDEATHSIG, SIGTERM);
    if (getppid() != parent)
        return 1;
    signal(SIGPIPE, SIG_IGN);
    fcntl(STDOUT_FILENO, F_SETPIPE_SZ, 1 << 20);    /* fewer wakeups; fine if refused */

    picture = calloc((size_t)width * height, 4);
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    pthread_cond_init(&changed, &attr);

    pw_init(NULL, NULL);
    loop = pw_main_loop_new(NULL);
    pw_loop_add_signal(pw_main_loop_get_loop(loop), SIGTERM, on_signal, NULL);
    pw_loop_add_signal(pw_main_loop_get_loop(loop), SIGINT, on_signal, NULL);
    stream = pw_stream_new_simple(pw_main_loop_get_loop(loop), "usb-display",
        pw_properties_new(PW_KEY_MEDIA_TYPE, "Video", PW_KEY_MEDIA_CATEGORY, "Capture",
                          PW_KEY_MEDIA_ROLE, "Screen", NULL),
        &events, NULL);
    if (!picture || !stream)
        return 1;

    params[0] = spa_pod_builder_add_object(&b,
        SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat,
        SPA_FORMAT_mediaType, SPA_POD_Id(SPA_MEDIA_TYPE_video),
        SPA_FORMAT_mediaSubtype, SPA_POD_Id(SPA_MEDIA_SUBTYPE_raw),
        SPA_FORMAT_VIDEO_format, SPA_POD_CHOICE_ENUM_Id(3, SPA_VIDEO_FORMAT_BGRx,
            SPA_VIDEO_FORMAT_BGRx, SPA_VIDEO_FORMAT_BGRA),
        SPA_FORMAT_VIDEO_size, SPA_POD_Rectangle(&SPA_RECTANGLE(width, height)),
        SPA_FORMAT_VIDEO_framerate, SPA_POD_Fraction(&SPA_FRACTION(0, 1)),
        SPA_FORMAT_VIDEO_maxFramerate, SPA_POD_CHOICE_RANGE_Fraction(
            &SPA_FRACTION(fps, 1), &SPA_FRACTION(1, 1), &SPA_FRACTION(fps, 1)));
    if (pw_stream_connect(stream, PW_DIRECTION_INPUT, strtoul(argv[1], NULL, 10),
                          PW_STREAM_FLAG_AUTOCONNECT | PW_STREAM_FLAG_MAP_BUFFERS,
                          params, 1) < 0) {
        fprintf(stderr, "cursor_capture: cannot connect to node %s\n", argv[1]);
        return 1;
    }
    if (pthread_create(&thread, NULL, writer, NULL))
        return 1;
    pw_main_loop_run(loop);
    _exit(exit_code);           /* the writer may be blocked on the pipe */
}
