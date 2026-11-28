package com.alan.phone.displaycollector;

import static org.junit.Assert.assertTrue;

import android.os.Bundle;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.junit.Test;
import org.junit.runner.RunWith;

/**
 * Fixed instrumentation host for the Phase 3D-D ADB bridge.
 *
 * It accepts only the pinned correlation id and a caller-supplied, positive
 * display id, emits exactly one bounded JSON line between sentinels, and never
 * runs a shell hierarchy dump. Building the APK is source-side only;
 * installing and executing it requires separate physical approval.
 */
@RunWith(AndroidJUnit4.class)
public final class DisplayCollectorInstrumentationTest {

    private static final String JSON_START = "__ALAN_COLLECTOR_JSON__";
    private static final String JSON_END = "__ALAN_COLLECTOR_END__";

    @Test
    public void collect() {
        Bundle args = InstrumentationRegistry.getArguments();
        String correlationId = args.getString("correlation_id", "");
        String rawDisplayId = args.getString("display_id", "");

        assertTrue("correlation_id is required", correlationId.startsWith("obs_"));
        assertTrue("display_id is required", rawDisplayId != null && !rawDisplayId.isEmpty());

        int displayId = Integer.parseInt(rawDisplayId);
        assertTrue("display_id must be positive", displayId > 0);

        DisplayAccessibilityCollector collector =
                new DisplayAccessibilityCollector(InstrumentationRegistry.getInstrumentation());
        String payload = collector.collectJson(correlationId, displayId);

        // Android remaps System.out to logcat in app processes, and the app's
        // stdout FD is not the bridge channel. Instrumentation status is the
        // only bounded channel the ADB watcher actually receives.
        Bundle status = new Bundle();
        status.putString("alan_collector_payload", JSON_START + payload + JSON_END);
        InstrumentationRegistry.getInstrumentation().sendStatus(42, status);
    }
}
