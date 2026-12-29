// Только вывод в приватном KWin. Клавиатура создаётся из полученного от него fd.
#include <libei.h>
#include <poll.h>
#include <stddef.h>

static struct ei *ctx;
static struct ei_device *keyboard;

int start(int fd) {
    ctx = ei_new_sender(NULL);
    if (!ctx || ei_setup_backend_fd(ctx, fd) < 0)
        return 0;
    struct pollfd pfd = { .fd = ei_get_fd(ctx), .events = POLLIN };
    for (int i = 0; i < 30; i++) {
        ei_dispatch(ctx);
        struct ei_event *event;
        while ((event = ei_get_event(ctx))) {
            enum ei_event_type type = ei_event_get_type(event);
            if (type == EI_EVENT_SEAT_ADDED)
                ei_seat_bind_capabilities(ei_event_get_seat(event), EI_DEVICE_CAP_KEYBOARD, NULL);
            if (!keyboard && type == EI_EVENT_DEVICE_RESUMED &&
                    ei_device_has_capability(ei_event_get_device(event), EI_DEVICE_CAP_KEYBOARD)) {
                keyboard = ei_device_ref(ei_event_get_device(event));
                ei_device_start_emulating(keyboard, 1);
            }
            ei_event_unref(event);
        }
        if (keyboard)
            return 1;
        poll(&pfd, 1, 100);
    }
    return 0;
}

void send_key(int code, int value) {
    ei_device_keyboard_key(keyboard, code, value);
    ei_device_frame(keyboard, ei_now(ctx));
    ei_dispatch(ctx);
}

void stop(void) {
    ei_device_stop_emulating(keyboard);
    ei_dispatch(ctx);
    ei_device_unref(keyboard);
    ei_unref(ctx);
}
