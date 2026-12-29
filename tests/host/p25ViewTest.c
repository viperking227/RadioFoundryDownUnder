// SPDX-License-Identifier: MIT
// Copyright (c) 2026 The RadioFoundry Authors
#include <stdio.h>
#include <string.h>
#include "debuglink/debuglink.h"
#include "debuglink/dl_frame.h"
#include "board.h"
#include "radio/radio_p25.h"

static int failures;
#define CHECK(cond) do { if (!(cond)) { printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); failures++; } } while (0)

static radio_p25_trunk_view_t wide;

const board_t board = { 0 };

uint32_t p25_engine_fit(const hal_air_t *air) { return 0; }
void radio_p25_settings(radio_p25_settings_t *out) { memset(out, 0, sizeof *out); }
bool radio_p25_in_force(radio_p25_settings_t *out) { (void)out; return false; }
void radio_p25_stats(radio_p25_stats_t *out) { memset(out, 0, sizeof *out); }
void radio_p25_reset_stats(void) {}
void radio_p25_trunk_view(radio_p25_trunk_view_t *out) { *out = wide; }
uint8_t radio_p25_p2_able(void) { return 0xFF; }
uint8_t radio_p25_p2_why(void) { return 0xFF; }

static size_t section(char *buf, bool *full, void (*render)(dl_text_t *))
{
	dl_text_t t;
	dl_text_init(&t, buf, DL_REPLY_MAX - 6u - 16u);
	render(&t);
	*full = t.full;
	buf[t.len] = '\0';
	return t.len;
}

static bool has(const char *text, const char *key)
{
	return strstr(text, key) != NULL;
}

static void check_keys(const char *text, const char *const *keys, size_t count)
{
	size_t i;

	for (i = 0; i < count; i++)
		CHECK(has(text, keys[i]));
}

static const char *const trunk_keys[] = {
	"p25t.built=", "p25t.on=", "p25t.state=", "p25t.cc=", "p25t.cc_list=", "p25t.cc_hz=",
	"p25t.voice_hz=", "p25t.nac=", "p25t.wacn=", "p25t.sysid=", "p25t.rfss=", "p25t.site=",
	"p25t.tg=", "p25t.src=", "p25t.dst=", "p25t.unit_call=", "p25t.enc=", "p25t.idens=",
	"p25t.learned=", "p25t.refused=", "p25t.refused_tg=", "p25t.fallback=", "p25t.blocks=",
	"p25t.crc_fail=", "p25t.crc_taken=", "p25t.unverified=", "p25t.mfr=", "p25t.mbt=",
	"p25t.mbt_op=", "p25t.pdu_other=", "p25t.grants=", "p25t.follows=", "p25t.enc_skip=",
	"p25t.tdma=", "p25t.no_iden=", "p25t.wrong_sys=", "p25t.hunts=", "p25t.cc_lost=",
	"p25t.voice_lost=", "p25t.wrong_call=", "p25t.retunes=", "p25t.untuned=", "p25t.skips=",
};

static const char *const trunk_tx_keys[] = {
	"p25t.tx=", "p25t.reg=", "p25t.req=", "p25t.aff_tg=", "p25t.talk_hz=", "p25t.deny_svc=",
	"p25t.deny_reason=", "p25t.reg_tx=", "p25t.reg_ok=", "p25t.aff_tx=", "p25t.aff_ok=",
	"p25t.req_tx=", "p25t.req_grant=", "p25t.denials=", "p25t.queued=", "p25t.timeouts=",
	"p25t.send_fail=", "p25t.inb_busy=", "p25t.bursts=", "p25t.burst_refused=", "p25t.tdma_rx=",
	"p25t.slot=", "p25t.p2_why=",
};

int main(void)
{
	static char trunk[DL_REPLY_MAX];
	static char trunk_tx[DL_REPLY_MAX];
	bool full;

	memset(&wide, 0xFF, sizeof wide);
	wide.on = wide.tx = true;
	wide.v.fallback = wide.v.unit_call = wide.v.enc = wide.v.unverified = wide.v.sys_ok = true;

	section(trunk, &full, debuglink_view_p25_trunk);
	CHECK(!full);
	check_keys(trunk, trunk_keys, sizeof trunk_keys / sizeof trunk_keys[0]);
	CHECK(!has(trunk, "p25t.tx=") && !has(trunk, "p25t.p2_why="));

	section(trunk_tx, &full, debuglink_view_p25_trunk_tx);
	CHECK(!full);
	check_keys(trunk_tx, trunk_tx_keys, sizeof trunk_tx_keys / sizeof trunk_tx_keys[0]);
	CHECK(has(trunk_tx, "p25t.p2_why=255\n"));
	CHECK(!has(trunk_tx, "p25t.on=") && !has(trunk_tx, "p25t.skips="));

	printf("p25ViewTest: %d failures\n", failures);
	return failures ? 1 : 0;
}
