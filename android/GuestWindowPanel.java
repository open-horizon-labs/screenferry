package dev.daylight.display;

import android.app.AlertDialog;
import android.text.TextUtils;
import android.view.View;
import android.view.WindowManager;
import android.widget.*;
import java.io.IOException;
import java.util.List;
import java.util.function.Consumer;

/** APPS1 titles and handles live only in the current chooser. */
final class GuestWindowPanel {
    private final Viewer viewer;
    private final AlertDialog dialog;
    private final TextView message;
    private final CheckBox keyboard, pointer;
    private final RadioGroup choices;
    private final Button open, refresh;
    private Tailnet query;
    private GuestWindows.Window selected;

    GuestWindowPanel(Viewer viewer, String platform, Tailnet lookup, Consumer<Tailnet> connect) {
        this.viewer = viewer;
        ScrollView scroll = new ScrollView(viewer);
        LinearLayout body = new LinearLayout(viewer);
        body.setOrientation(LinearLayout.VERTICAL);
        int gap = dp(20);
        body.setPadding(gap, 0, gap, 0);
        scroll.addView(body);
        message = new TextView(viewer);
        message.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        body.addView(message);
        keyboard = new CheckBox(viewer);
        keyboard.setText("Use a hardware keyboard");
        keyboard.setMinHeight(dp(48));
        body.addView(keyboard);
        pointer = new CheckBox(viewer);
        pointer.setText("Use touch or a mouse as the pointer");
        pointer.setMinHeight(dp(48));
        body.addView(pointer);
        choices = new RadioGroup(viewer);
        body.addView(choices);
        dialog = viewer.showFleetDialog(new AlertDialog.Builder(viewer).setTitle(platform + " app windows")
                .setView(scroll).setNegativeButton("Cancel", null).setNeutralButton("Refresh", null)
                .setPositiveButton("View window", null), this::release);
        dialog.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        open = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
        CompoundButton.OnCheckedChangeListener grant = (button, checked) ->
                open.setText(keyboard.isChecked() || pointer.isChecked() ? "Open with input" : "View window");
        keyboard.setOnCheckedChangeListener(grant);
        pointer.setOnCheckedChangeListener(grant);
        open.setOnClickListener(v -> {
            if (selected == null || !active() || !dialog.getWindow().getDecorView().hasWindowFocus()) return;
            Tailnet stream = selected.open(keyboard.isChecked(), pointer.isChecked());
            selected = null;
            dialog.dismiss();
            connect.accept(stream);
        });
        refresh = dialog.getButton(AlertDialog.BUTTON_NEUTRAL);
        refresh.setOnClickListener(v -> { if (active() && query == null) load(lookup.probe()); });
        load(lookup);
    }

    private int dp(int value) {
        return Math.round(value * viewer.getResources().getDisplayMetrics().density);
    }

    private boolean active() {
        return viewer.resumed && viewer.fleetDialog == dialog && dialog.isShowing();
    }

    void dismiss() {
        release();
        dialog.dismiss();
    }

    private void release() {
        if (query != null) query.cancel();
        query = null;
        selected = null;
        if (viewer.windowPanel == this) viewer.windowPanel = null;
    }

    private void load(Tailnet route) {
        query = route;
        selected = null;
        open.setEnabled(false);
        refresh.setEnabled(false);
        choices.setOnCheckedChangeListener(null);
        choices.clearCheck();
        choices.removeAllViews();
        keyboard.setChecked(false);
        pointer.setChecked(false);
        keyboard.setVisibility(View.GONE);
        pointer.setVisibility(View.GONE);
        message.setText("Looking for windows on " + route.host + "…");
        new Thread(() -> {
            try {
                List<GuestWindows.Window> windows = GuestWindows.list(route);
                viewer.runOnUiThread(() -> show(route, windows, "No windows to share. Open an app on the computer, then refresh."));
            } catch (IOException e) {
                String reason = Tailnet.lookupAdvice(e, "Can’t list windows. Check the workspace and that window sharing is available, then refresh.");
                viewer.runOnUiThread(() -> show(route, java.util.Collections.emptyList(), reason));
            }
        }, "List guest windows").start();
    }

    private void show(Tailnet route, List<GuestWindows.Window> windows, String empty) {
        if (!active() || query != route) return;
        query = null;
        refresh.setEnabled(true);
        if (windows.isEmpty()) {
            message.setText(empty);
            return;
        }
        message.setText(route.host + " · " + route.workspace + "\nChoose one window. Leave both controls off to view only.");
        keyboard.setVisibility(View.VISIBLE);
        pointer.setVisibility(View.VISIBLE);
        for (GuestWindows.Window window : windows) {
            RadioButton row = new RadioButton(viewer);
            row.setId(View.generateViewId());
            row.setMinHeight(dp(56));
            row.setText(window.title.isEmpty() ? window.app : window.app + "\n" + window.title);
            row.setMaxLines(3);
            row.setEllipsize(TextUtils.TruncateAt.END);
            choices.addView(row, -1, -2);
        }
        choices.setOnCheckedChangeListener((group, id) -> {
            int index = group.indexOfChild(group.findViewById(id));
            selected = index < 0 ? null : windows.get(index);
            open.setEnabled(selected != null);
        });
    }
}
