package com.alan.phone.displaycollector;

import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.Instrumentation;
import android.app.UiAutomation;
import android.content.Context;
import android.graphics.Rect;
import android.hardware.display.DisplayManager;
import android.os.Build;
import android.os.Bundle;
import android.util.DisplayMetrics;
import android.util.SparseArray;
import android.view.Display;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Pattern;

/**
 * Source-only Android 11 display-scoped accessibility collector.
 *
 * This class is read-only. It obtains UiAutomation from the Instrumentation
 * passed by an approved instrumentation host, enumerates windows through
 * getWindowsOnAllDisplays(), and uses each window's real getDisplayId() and
 * getRoot(). It never performs a UI action, injects input, captures a screen,
 * opens a network connection, or writes a file.
 *
 * The returned JSON is a diagnostics/evidence payload. Its association_status
 * is VERIFIED only when the window display id equals the caller-supplied
 * expected display id, the API level is Android 11+, the root is present, and
 * display metrics came from DisplayManager for that same id. There is no
 * physical display 0 fallback.
 *
 * The Gradle and instrumentation scaffolding is buildable with the pinned
 * official wrapper. Building the APKs does not install or execute them;
 * physical validation remains separately approval-controlled.
 */
public final class DisplayAccessibilityCollector {

    public static final int PROTOCOL_VERSION = 1;

    private static final int MAX_WINDOWS = 64;
    private static final int MAX_NODES = 500;
    private static final int MAX_DEPTH = 20;
    private static final int MAX_TEXT_CHARS = 120;
    private static final int MAX_FIELD_CHARS = 200;
    private static final int MAX_STATUS_CHARS = 80;
    private static final long MAX_OUTPUT_BYTES = 2_000_000L;

    private static final String VERIFIED = "VERIFIED";
    private static final String UNVERIFIED = "UNVERIFIED";
    private static final String CONFLICT = "CONFLICT";
    private static final String UNAVAILABLE = "UNAVAILABLE";

    private static final String METRICS_SOURCE = "DisplayManager";

    private static final Pattern SENSITIVE = Pattern.compile(
            "(?i)\\b(?:bank|banking|upi|pay|payment|payments|paytm|phonepe|"
            + "google pay|paypal|wallet|transfer|finance|invest|trading|"
            + "purchase|buy now|checkout|subscribe|subscription|account balance|"
            + "credit card|card|cvv|otp|device admin|factory reset|bootloader|"
            + "developer options|delete account|password|credential|private message|"
            + "messages?|chat|whatsapp|telegram|send|post|reply|comment|share|"
            + "tweet|install|uninstall|permission|login|auth|account)\\b");

    private final Instrumentation instrumentation;

    public DisplayAccessibilityCollector(Instrumentation instrumentation) {
        if (instrumentation == null) {
            throw new IllegalArgumentException("instrumentation is required");
        }
        this.instrumentation = instrumentation;
    }

    /** Instrumentation-friendly wrapper; carries JSON only, never raw views. */
    public Bundle collect(String correlationId, int expectedDisplayId) {
        Bundle result = new Bundle();
        result.putString("payload", collectJson(correlationId, expectedDisplayId));
        return result;
    }

    /** Return one bounded JSON payload for the caller-supplied display id. */
    public String collectJson(String correlationId, int expectedDisplayId) {
        JSONObject root = new JSONObject();
        try {
            put(root, "protocol_version", PROTOCOL_VERSION);
            put(root, "correlation_id", cleanId(correlationId));
            put(root, "captured_at", Instant.now().toString());
            put(root, "display_id", expectedDisplayId);
            put(root, "display_width", 0);
            put(root, "display_height", 0);
            put(root, "display_metrics_source", "unavailable");
            put(root, "windows_seen", new JSONArray());
            put(root, "observations", new JSONArray());
            put(root, "association_status", UNAVAILABLE);
            put(root, "collector_status", "INVALID_ARGUMENT");

            if (!validCorrelationId(correlationId) || expectedDisplayId <= 0) {
                return finalizePayload(root);
            }
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
                put(root, "collector_status", "UNSUPPORTED_API");
                return finalizePayload(root);
            }

            DisplayMetrics metrics = readDisplayMetrics(expectedDisplayId);
            if (metrics == null) {
                put(root, "collector_status", "DISPLAY_UNAVAILABLE");
                return finalizePayload(root);
            }
            put(root, "display_width", metrics.widthPixels);
            put(root, "display_height", metrics.heightPixels);
            put(root, "display_metrics_source", METRICS_SOURCE);

            Api30.collect(instrumentation, correlationId, expectedDisplayId, metrics, root);
        } catch (Throwable failure) {
            // Fixed categories only. A device-side exception must not leak text.
            put(root, "association_status", UNAVAILABLE);
            put(root, "collector_status", "ERROR");
            put(root, "windows_seen", new JSONArray());
            put(root, "observations", new JSONArray());
        }
        return finalizePayload(root);
    }

    private DisplayMetrics readDisplayMetrics(int displayId) {
        DisplayManager manager =
                (DisplayManager) instrumentation.getContext().getSystemService(Context.DISPLAY_SERVICE);
        if (manager == null) {
            return null;
        }
        Display display = manager.getDisplay(displayId);
        if (display == null || display.getDisplayId() != displayId) {
            return null;
        }
        DisplayMetrics metrics = new DisplayMetrics();
        display.getRealMetrics(metrics);
        if (metrics.widthPixels <= 0 || metrics.heightPixels <= 0) {
            return null;
        }
        return metrics;
    }

    private static String finalizePayload(JSONObject root) {
        String json = root.toString();
        if (json.getBytes(StandardCharsets.UTF_8).length <= MAX_OUTPUT_BYTES) {
            return json;
        }
        JSONObject minimal = new JSONObject();
        try {
            put(minimal, "protocol_version", PROTOCOL_VERSION);
            put(minimal, "correlation_id", cleanId(root.optString("correlation_id", "")));
            put(minimal, "captured_at", root.optString("captured_at", ""));
            put(minimal, "display_id", root.optInt("display_id", 0));
            put(minimal, "display_width", 0);
            put(minimal, "display_height", 0);
            put(minimal, "display_metrics_source", "unavailable");
            put(minimal, "windows_seen", new JSONArray());
            put(minimal, "observations", new JSONArray());
            put(minimal, "association_status", UNAVAILABLE);
            put(minimal, "collector_status", "LIMIT_EXCEEDED");
        } catch (Throwable ignored) {
            // The minimal object uses only constants and already-clean values.
        }
        return minimal.toString();
    }

    private static boolean validCorrelationId(String value) {
        return value != null && value.length() >= 4 && value.length() <= 120
                && value.startsWith("obs_");
    }

    private static String cleanId(String value) {
        String text = value == null ? "" : value;
        text = text.replaceAll("[\\x00-\\x1f]", " ");
        return text.length() > MAX_FIELD_CHARS ? text.substring(0, MAX_FIELD_CHARS) : text;
    }

    private static String safe(CharSequence value, int limit) {
        if (value == null) {
            return "";
        }
        String text = value.toString()
                .replace('\n', ' ')
                .replace('\r', ' ')
                .replace('\t', ' ');
        text = text.replaceAll("[\\x00-\\x1f]", " ");
        return text.length() > limit ? text.substring(0, limit) : text;
    }

    /** Fixed keys and bounded values must never abort the whole payload. */
    private static void put(JSONObject target, String key, Object value) {
        try {
            target.put(key, value);
        } catch (JSONException ignored) {
            // The field is omitted; all required fields are set defensively.
        }
    }

    /** API 30 calls are isolated so this class can load on older platforms. */
    private static final class Api30 {

        private Api30() {
        }

        static void collect(Instrumentation instrumentation, String correlationId,
                            int expectedDisplayId, DisplayMetrics metrics, JSONObject root) {
            UiAutomation ui = null;
            try {
                // Create the UiAutomation with the required flag from the
                // start; mutating the default instance after connection was
                // observed to return no windows on the pinned Android 11 ROM.
                try {
                    ui = instrumentation.getUiAutomation(
                            AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS);
                } catch (Throwable ignored) {
                    ui = null;
                }
                if (ui == null) {
                    put(root, "collector_status", "UI_AUTOMATION_UNAVAILABLE");
                    return;
                }
                try {
                    AccessibilityServiceInfo scopedInfo = ui.getServiceInfo();
                    if (scopedInfo != null) {
                        scopedInfo.flags |= AccessibilityServiceInfo.FLAG_RETRIEVE_INTERACTIVE_WINDOWS;
                        ui.setServiceInfo(scopedInfo);
                    }
                } catch (Throwable ignored) {
                    // Flags are best effort; the scoped connection itself is required.
                }

                SparseArray<List<AccessibilityWindowInfo>> windows =
                        ui.getWindowsOnAllDisplays();
                if (windows == null) {
                    put(root, "collector_status", "WINDOWS_UNAVAILABLE");
                    return;
                }

                JSONArray seen = new JSONArray();
                JSONArray observations = new JSONArray();
                int examined = 0;
                boolean conflict = false;
                boolean unverified = false;
                boolean unavailable = false;
                boolean anyTarget = false;
                String firstCollectorStatus = "OK";

                List<AccessibilityWindowInfo> visibleWindows = new ArrayList<>();
                for (int displayIndex = 0; displayIndex < windows.size(); displayIndex++) {
                    List<AccessibilityWindowInfo> displayWindows = windows.valueAt(displayIndex);
                    if (displayWindows == null) {
                        continue;
                    }
                    for (AccessibilityWindowInfo candidate : displayWindows) {
                        if (candidate != null && visibleWindows.size() < MAX_WINDOWS) {
                            visibleWindows.add(candidate);
                        }
                    }
                }
                for (int index = 0; index < visibleWindows.size(); index++) {
                    AccessibilityWindowInfo window = visibleWindows.get(index);
                    if (examined >= MAX_WINDOWS) {
                        continue;
                    }
                    examined++;

                    AccessibilityNodeInfo node = null;
                    try {
                        int windowDisplayId = window.getDisplayId();
                        int windowId = window.getId();
                        int windowType = window.getType();
                        node = safeRoot(window);
                        seen.put(describeWindow(
                                windowDisplayId, windowId, windowType, node != null));

                        if (windowDisplayId != expectedDisplayId) {
                            continue;
                        }
                        anyTarget = true;

                        JSONObject observation = buildObservation(
                                window, node, windowDisplayId,
                                expectedDisplayId, metrics, correlationId);
                        observations.put(observation);

                        String status = observation.optString("association_status", UNVERIFIED);
                        String collector = observation.optString("collector_status", "ERROR");
                        if (!"OK".equals(collector) && "OK".equals(firstCollectorStatus)) {
                            firstCollectorStatus = collector;
                        }
                        if (CONFLICT.equals(status)) {
                            conflict = true;
                        } else if (UNAVAILABLE.equals(status)) {
                            unavailable = true;
                        } else if (!VERIFIED.equals(status)) {
                            unverified = true;
                        }
                    } catch (RuntimeException disappeared) {
                        anyTarget = true;
                        observations.put(disappearedObservation(
                                correlationId, expectedDisplayId, metrics));
                        unverified = true;
                        if ("OK".equals(firstCollectorStatus)) {
                            firstCollectorStatus = "WINDOW_DISAPPEARED";
                        }
                    } finally {
                        if (node != null) {
                            try {
                                node.recycle();
                            } catch (RuntimeException ignored) {
                                // Release is best effort; never mask the result.
                            }
                        }
                        try {
                            window.recycle();
                        } catch (RuntimeException ignored) {
                            // Release is best effort; never mask the result.
                        }
                    }
                }

                put(root, "windows_seen", seen);
                put(root, "observations", observations);

                if (!anyTarget) {
                    put(root, "association_status", UNAVAILABLE);
                    put(root, "collector_status", "NO_TARGET_WINDOWS");
                } else if (conflict) {
                    put(root, "association_status", CONFLICT);
                    put(root, "collector_status", firstCollectorStatus);
                } else if (unavailable) {
                    put(root, "association_status", UNAVAILABLE);
                    put(root, "collector_status", firstCollectorStatus);
                } else if (unverified || !"OK".equals(firstCollectorStatus)) {
                    put(root, "association_status", UNVERIFIED);
                    put(root, "collector_status", firstCollectorStatus);
                } else {
                    put(root, "association_status", VERIFIED);
                    put(root, "collector_status", "OK");
                }
            } catch (Throwable failure) {
                put(root, "association_status", UNAVAILABLE);
                put(root, "collector_status", "ERROR");
                put(root, "windows_seen", new JSONArray());
                put(root, "observations", new JSONArray());
            } finally {
                // The UiAutomation connection lives only for this short-lived
                // instrumentation process; no explicit teardown is required.
            }
        }

        private static AccessibilityNodeInfo safeRoot(AccessibilityWindowInfo window) {
            try {
                return window.getRoot();
            } catch (RuntimeException failure) {
                return null;
            }
        }

        private static JSONObject describeWindow(int displayId, int windowId, int windowType,
                                                 boolean rootAvailable) {
            JSONObject item = new JSONObject();
            try {
                put(item, "display_id", displayId);
                put(item, "window_id", windowId);
                put(item, "window_type", windowType);
                put(item, "root_available", rootAvailable);
            } catch (Throwable ignored) {
                put(item, "root_available", false);
            }
            return item;
        }

        private static JSONObject disappearedObservation(String correlationId, int displayId,
                                                         DisplayMetrics metrics) {
            String capturedAt = Instant.now().toString();
            JSONObject observation = baseObservation(
                    correlationId, capturedAt, displayId, 0, 0, null, metrics);
            setStatus(observation, UNVERIFIED, "WINDOW_DISAPPEARED");
            JSONObject hierarchy = emptyHierarchy(displayId);
            put(hierarchy, "correlation_id", cleanId(correlationId));
            put(hierarchy, "captured_at", capturedAt);
            put(observation, "hierarchy", hierarchy);
            return observation;
        }

        private static JSONObject buildObservation(AccessibilityWindowInfo window,
                                                   AccessibilityNodeInfo node,
                                                   int displayId, int expectedDisplayId,
                                                   DisplayMetrics metrics, String correlationId) {
            int windowId = 0;
            int windowType = 0;
            Rect windowBounds = new Rect();
            String collectorStatus = "OK";
            String association = VERIFIED;
            String capturedAt = Instant.now().toString();

            try {
                windowId = window.getId();
                windowType = window.getType();
                window.getBoundsInScreen(windowBounds);
            } catch (RuntimeException failure) {
                collectorStatus = "WINDOW_DISAPPEARED";
                association = UNVERIFIED;
            }
            // Diagnostic payloads use non-negative sentinels so the Python
            // validator can consume them without treating them as malformed.
            if (windowId < 0) {
                windowId = 0;
            }
            if (windowType < 0) {
                windowType = 0;
            }

            if ("OK".equals(collectorStatus) && displayId <= 0) {
                collectorStatus = "INVALID_DISPLAY_ID";
                association = CONFLICT;
            }
            if ("OK".equals(collectorStatus) && displayId != expectedDisplayId) {
                collectorStatus = "DISPLAY_CONFLICT";
                association = CONFLICT;
            }
            if ("OK".equals(collectorStatus) && windowId < 0) {
                collectorStatus = "INVALID_WINDOW_ID";
                association = UNVERIFIED;
            }
            if ("OK".equals(collectorStatus) && !validRect(windowBounds, metrics)) {
                collectorStatus = "INVALID_WINDOW_BOUNDS";
                association = UNVERIFIED;
            }
            if ("OK".equals(collectorStatus) && node == null) {
                collectorStatus = "MISSING_ROOT";
                association = UNVERIFIED;
            }

            Counter counter = new Counter();
            JSONObject hierarchy = emptyHierarchy(displayId);
            if ("OK".equals(collectorStatus)) {
                try {
                    JSONObject rootNode = nodeObject(node, 0, counter);
                    hierarchy = new JSONObject();
                    put(hierarchy, "display_id", displayId);
                    put(hierarchy, "node_count", counter.count);
                    put(hierarchy, "truncated", counter.truncated);
                    put(hierarchy, "root", rootNode == null ? JSONObject.NULL : rootNode);
                } catch (RuntimeException failure) {
                    collectorStatus = "WINDOW_DISAPPEARED";
                    association = UNVERIFIED;
                    hierarchy = emptyHierarchy(displayId);
                }
            }

            if ("OK".equals(collectorStatus) && counter.disappeared) {
                collectorStatus = "WINDOW_DISAPPEARED";
                association = UNVERIFIED;
            }
            if ("OK".equals(collectorStatus) && counter.limitExceeded) {
                collectorStatus = "LIMIT_EXCEEDED";
                association = UNVERIFIED;
            }
            if ("OK".equals(collectorStatus) && counter.sensitive) {
                collectorStatus = "BLOCKED_SENSITIVE_SCREEN";
                association = UNVERIFIED;
                hierarchy = emptyHierarchy(displayId);
            }
            if ("OK".equals(collectorStatus) && counter.count == 0) {
                collectorStatus = "INCOMPLETE";
                association = UNVERIFIED;
            }

            put(hierarchy, "correlation_id", cleanId(correlationId));
            put(hierarchy, "captured_at", capturedAt);
            JSONObject observation = baseObservation(
                    correlationId, capturedAt, displayId, windowId, windowType,
                    rectObject(windowBounds), metrics);
            put(observation, "hierarchy", hierarchy);
            setStatus(observation, association, collectorStatus);
            return observation;
        }

        private static JSONObject baseObservation(String correlationId, String capturedAt,
                                                  int displayId, int windowId, int windowType,
                                                  JSONObject windowBounds,
                                                  DisplayMetrics metrics) {
            JSONObject observation = new JSONObject();
            try {
                put(observation, "protocol_version", PROTOCOL_VERSION);
                put(observation, "correlation_id", cleanId(correlationId));
                put(observation, "captured_at", capturedAt);
                put(observation, "display_id", displayId);
                put(observation, "window_id", windowId);
                put(observation, "window_type", windowType);
                put(observation, "window_bounds", windowBounds == null ? JSONObject.NULL : windowBounds);
                put(observation, "display_width", metrics.widthPixels);
                put(observation, "display_height", metrics.heightPixels);
            } catch (Throwable ignored) {
                // All values are constants or bounded primitives.
            }
            return observation;
        }

        private static void setStatus(JSONObject observation, String association, String collector) {
            try {
                put(observation, "association_status", association);
                put(observation, "collector_status", collector.length() > MAX_STATUS_CHARS
                        ? collector.substring(0, MAX_STATUS_CHARS) : collector);
            } catch (Throwable ignored) {
                // Fixed vocabulary only.
            }
        }

        private static JSONObject emptyHierarchy(int displayId) {
            JSONObject hierarchy = new JSONObject();
            try {
                put(hierarchy, "display_id", displayId);
                put(hierarchy, "node_count", 0);
                put(hierarchy, "truncated", false);
                put(hierarchy, "root", JSONObject.NULL);
            } catch (Throwable ignored) {
                // Constants only.
            }
            return hierarchy;
        }

        private static JSONObject rectObject(Rect rect) {
            JSONObject bounds = new JSONObject();
            try {
                put(bounds, "left", rect.left);
                put(bounds, "top", rect.top);
                put(bounds, "right", rect.right);
                put(bounds, "bottom", rect.bottom);
            } catch (Throwable ignored) {
                // Integers only.
            }
            return bounds;
        }

        private static boolean validRect(Rect rect, DisplayMetrics metrics) {
            return rect.left >= 0 && rect.top >= 0
                    && rect.right > rect.left && rect.bottom > rect.top
                    && rect.right <= metrics.widthPixels
                    && rect.bottom <= metrics.heightPixels;
        }

        private static JSONObject nodeObject(AccessibilityNodeInfo node, int depth, Counter counter) {
            if (node == null || depth > MAX_DEPTH) {
                return null;
            }
            if (counter.count >= MAX_NODES) {
                counter.limitExceeded = true;
                return null;
            }
            counter.count++;

            boolean password = node.isPassword();
            String text = password ? "" : safe(node.getText(), MAX_TEXT_CHARS);
            String description = password ? "" : safe(node.getContentDescription(), MAX_TEXT_CHARS);
            String resourceId = safe(node.getViewIdResourceName(), MAX_FIELD_CHARS);
            String className = safe(node.getClassName(), MAX_FIELD_CHARS);

            if (password) {
                counter.sensitive = true;
            }
            String evidence = text + " " + description + " " + resourceId + " " + className;
            if (SENSITIVE.matcher(evidence).find()) {
                counter.sensitive = true;
            }

            JSONObject item = new JSONObject();
            try {
                put(item, "id", "n" + counter.count);
                put(item, "text", text);
                put(item, "content_description", description);
                put(item, "resource_id", resourceId);
                put(item, "class_name", className);
                put(item, "password", password);
                put(item, "clickable", node.isClickable());
                put(item, "enabled", node.isEnabled());
                put(item, "focused", node.isFocused());
                put(item, "scrollable", node.isScrollable());
                Rect bounds = new Rect();
                node.getBoundsInScreen(bounds);
                put(item, "bounds", rectObject(bounds));
                put(item, "children", childObjects(node, depth, counter));
            } catch (RuntimeException failure) {
                counter.disappeared = true;
                return null;
            }
            return item;
        }

        private static JSONArray childObjects(AccessibilityNodeInfo node, int depth, Counter counter) {
            JSONArray children = new JSONArray();
            int count;
            try {
                count = node.getChildCount();
            } catch (RuntimeException failure) {
                counter.disappeared = true;
                return children;
            }
            for (int index = 0; index < count; index++) {
                AccessibilityNodeInfo child = null;
                try {
                    child = node.getChild(index);
                    JSONObject converted = nodeObject(child, depth + 1, counter);
                    if (converted != null) {
                        children.put(converted);
                    }
                } catch (RuntimeException failure) {
                    counter.disappeared = true;
                } finally {
                    if (child != null) {
                        try {
                            child.recycle();
                        } catch (RuntimeException ignored) {
                            // Release is best effort.
                        }
                    }
                }
            }
            return children;
        }

        private static final class Counter {
            int count;
            boolean truncated;
            boolean disappeared;
            boolean sensitive;
            boolean limitExceeded;
        }
    }
}
