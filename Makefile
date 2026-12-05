CC ?= cc
CFLAGS ?= -O2 -g -Wall -Wextra -Werror
PYTHON ?= python3
UNAME := $(shell uname -s)
ifeq ($(UNAME),Darwin)
EXT := dylib
SHARED := -dynamiclib
else
EXT := so
SHARED := -shared
endif

.PHONY: all demo test clean
all: sqlite-ttl.$(EXT)
sqlite-ttl.$(EXT): sqlite_ttl.c ttl_platform.h
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -fPIC $(SHARED) -pthread -o $@ $<
demo: all
	$(PYTHON) demo.py
test: all
	$(PYTHON) -m unittest -v test_ttl
clean:
	rm -f sqlite-ttl.dylib sqlite-ttl.so
