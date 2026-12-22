CFLAGS ?= -O2 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers

cursor_capture: cursor_capture.c
	$(CC) $(CFLAGS) $< -o $@ $$(pkg-config --cflags --libs libpipewire-0.3) -pthread

clean:
	rm -f cursor_capture
.PHONY: clean
