# Query the upstream lists without building or running a single C test.
# Invoke with make -f Makefile.kmiri.mk [IS_STATIC=1] [CASE=unistd/write].
override IS_REDOX := 1
override BUILD := .
IS_STATIC ?= 0
include Makefile.tests.mk

# run-once strips the dynamic prefix only, including for static-only binaries.
binary = $(patsubst ./%,%,$(1))
source = $(patsubst bins_expect_input/%,%,$(patsubst bins_static/%,%,$(patsubst bins_dynamic/%,%,$(call binary,$(1)))))
once = $(if $(wildcard expected/$(subst bins_dynamic/,,$(call binary,$(1))).stdout),stdout,status)
policy = $(if $(filter $(1),$(EXPECT_INPUT_BINS)),interactive,$(if $(filter $(1),$(EXPECT_BINS)),stdout,status))
selected := $(foreach b,$(sort $(BINS) $(EXPECT_BINS) $(EXPECT_INPUT_BINS)),$(if $(or $(if $(CASE),,1),$(filter $(CASE),$(call source,$(b)))),$(b)))

.PHONY: inventory
inventory:
	$(if $(strip $(selected)),,$(error No Redox test selected for CASE=$(CASE)))
	@printf '%s\t%s\t%s\t%s\n' binary source run run-once $(foreach b,$(selected),'$(call binary,$(b))' '$(call source,$(b))' '$(call policy,$(b))' '$(call once,$(b))')
