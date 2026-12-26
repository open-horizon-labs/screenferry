package dev.daylight.display;

import android.app.Dialog;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Typeface;
import android.text.Editable;
import android.text.TextWatcher;
import android.util.Base64;
import android.util.LruCache;
import android.view.*;
import android.widget.*;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Locale;
import org.json.*;

/** One catalog per live Send apps connection. Only the host commits selection changes. */
final class AppPicker extends BaseAdapter {
    private final Viewer viewer;
    private final Dialog dialog;
    private final EditText search;
    private final Button refresh;
    private final TextView status;
    private final ListView list;
    private final ArrayList<Row> visible = new ArrayList<>();
    private final LruCache<String, Bitmap> icons = new LruCache<>(96);
    private JSONObject catalog;
    private String error;
    private boolean pending;

    static JSONObject parse(byte[] bytes) throws JSONException {
        JSONObject state = new JSONObject(new String(bytes, StandardCharsets.UTF_8));
        if (state.has("error") && !(state.get("error") instanceof String)) throw new JSONException("Invalid error");
        if (!state.has("here") && !state.optString("error").isEmpty()) return state;
        for (String group : new String[]{"here", "windows", "apps"}) {
            JSONArray rows = state.getJSONArray(group);
            for (int i = 0; i < rows.length(); i++) {
                JSONObject row = rows.getJSONObject(i);
                if (!(row.get("id") instanceof String) || !(row.get("name") instanceof String) ||
                        !(row.get("detail") instanceof String)) throw new JSONException("Invalid app row");
            }
        }
        return state;
    }

    private int dp(int n) { return Math.round(n * viewer.getResources().getDisplayMetrics().density); }
    private Button button(String title) {
        Button b = new Button(dialog.getContext());
        b.setAllCaps(false);
        b.setText(title);
        b.setMinHeight(dp(48));
        return b;
    }

    AppPicker(Viewer viewer) {
        this.viewer = viewer;
        dialog = new Dialog(viewer, android.R.style.Theme_Material_Light_Dialog_NoActionBar);
        dialog.setTitle("Send apps");
        LinearLayout content = new LinearLayout(dialog.getContext());
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(16), dp(8), dp(16), dp(8));
        LinearLayout bar = new LinearLayout(dialog.getContext());
        bar.setGravity(Gravity.CENTER_VERTICAL);
        TextView title = new TextView(dialog.getContext());
        title.setText("Send apps");
        title.setTextAppearance(android.R.style.TextAppearance_Material_Title);
        bar.addView(title, new LinearLayout.LayoutParams(0, -2, 1));
        refresh = button("Refresh");
        refresh.setOnClickListener(v -> request("list", null));
        bar.addView(refresh);
        Button done = button("Done");
        done.setOnClickListener(v -> dialog.dismiss());
        bar.addView(done);
        content.addView(bar);
        search = new EditText(dialog.getContext());
        search.setSingleLine();
        search.setHint("Search windows and apps");
        search.setMinHeight(dp(48));
        content.addView(search);
        status = new TextView(dialog.getContext());
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        content.addView(status);
        list = new ListView(dialog.getContext());
        list.setAdapter(this);
        content.addView(list, new LinearLayout.LayoutParams(-1, 0, 1));
        search.addTextChangedListener(new TextWatcher() {
            public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            public void onTextChanged(CharSequence s, int start, int before, int count) {}
            public void afterTextChanged(Editable s) { filter(); list.setSelection(0); }
        });
        dialog.setContentView(content);
        dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN |
                WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
    }

    void resize() {
        if (dialog.isShowing()) dialog.getWindow().setLayout(Math.min(dp(600), viewer.layout.getWidth()), -1);
    }
    void show() {
        if (dialog.isShowing()) return;
        dialog.show();
        resize();
        request("list", null);
    }
    void close() { dialog.dismiss(); }

    private void request(String op, String id) {
        if (pending) return;
        JSONObject command = new JSONObject();
        try { command.put("op", op).put("id", id); }
        catch (JSONException impossible) { throw new AssertionError(impossible); }
        byte[] data = command.toString().getBytes(StandardCharsets.UTF_8);
        pending = data.length <= 4096 && viewer.touch.record(16, 0, 0, data.length, data);
        error = pending ? null : "Couldn’t reach the computer. Refresh to try again.";
        filter();
    }
    void apply(JSONObject state) {
        if (!pending) return;
        pending = false;
        error = state.optString("error", null);
        if (state.has("here")) catalog = state;
        filter();
        list.setSelection(0);
    }

    private static final class Row {
        final String label, op;
        final JSONObject item;
        Row(String label, String op, JSONObject item) { this.label = label; this.op = op; this.item = item; }
    }
    private void group(String key, String title, String label, String op, String query) {
        JSONArray items = catalog.optJSONArray(key);
        boolean first = true;
        for (int i = 0; i < items.length(); i++) {
            JSONObject item = items.optJSONObject(i);
            if (!query.isEmpty() && !item.optString("name").toLowerCase(Locale.ROOT).contains(query) &&
                    !item.optString("detail").toLowerCase(Locale.ROOT).contains(query)) continue;
            if (first) visible.add(new Row(title, null, null));
            first = false;
            visible.add(new Row(label, op, item));
        }
    }
    private void filter() {
        String query = search.getText().toString().trim().toLowerCase(Locale.ROOT);
        visible.clear();
        if (catalog != null) {
            group("here", "On this tablet", "Put Away", "put", query);
            group("windows", "Available windows", "Bring Here", "bring", query);
            group("apps", "New window", "Open", "launch", query);
        }
        String message = pending ? "Updating windows and apps…" : error;
        if (message == null && visible.isEmpty()) message = query.isEmpty() ?
                "No windows or apps available. Refresh to check again." : "No matches. Try another window title or app name.";
        status.setText(message);
        status.setVisibility(message == null ? View.GONE : View.VISIBLE);
        refresh.setEnabled(!pending);
        notifyDataSetChanged();
    }

    @Override public int getCount() { return visible.size(); }
    @Override public Row getItem(int position) { return visible.get(position); }
    @Override public long getItemId(int position) { return position; }
    @Override public int getViewTypeCount() { return 2; }
    @Override public int getItemViewType(int position) { return getItem(position).item == null ? 0 : 1; }
    @Override public boolean areAllItemsEnabled() { return false; }
    @Override public boolean isEnabled(int position) { return false; }

    private Bitmap icon(String data) {
        if (data.isEmpty()) return null;
        Bitmap bitmap = icons.get(data);
        if (bitmap == null) {
            try {
                byte[] png = Base64.decode(data, Base64.DEFAULT);
                bitmap = BitmapFactory.decodeByteArray(png, 0, png.length);
                if (bitmap != null) icons.put(data, bitmap);
            } catch (IllegalArgumentException invalidIcon) { return null; }
        }
        return bitmap;
    }

    @Override public View getView(int position, View recycled, ViewGroup parent) {
        Row row = getItem(position);
        if (row.item == null) {
            TextView header = recycled == null ? new TextView(parent.getContext()) : (TextView)recycled;
            header.setTypeface(Typeface.DEFAULT_BOLD);
            header.setAccessibilityHeading(true);
            header.setPadding(0, dp(16), 0, dp(8));
            header.setText(row.label);
            return header;
        }
        LinearLayout line = (LinearLayout)recycled;
        if (line == null) {
            line = new LinearLayout(parent.getContext());
            line.setGravity(Gravity.CENTER_VERTICAL);
            line.setPadding(0, dp(6), 0, dp(6));
            line.addView(new ImageView(parent.getContext()), dp(32), dp(32));
            LinearLayout labels = new LinearLayout(parent.getContext());
            labels.setOrientation(LinearLayout.VERTICAL);
            labels.setPadding(dp(8), 0, dp(8), 0);
            TextView name = new TextView(parent.getContext());
            name.setTextAppearance(android.R.style.TextAppearance_Material_Subhead);
            labels.addView(name);
            labels.addView(new TextView(parent.getContext()));
            line.addView(labels, new LinearLayout.LayoutParams(0, -2, 1));
            line.addView(button(null));
        }
        String name = row.item.optString("name"), detail = row.item.optString("detail");
        ImageView image = (ImageView)line.getChildAt(0);
        Bitmap bitmap = icon(row.item.optString("icon"));
        image.setImageBitmap(bitmap);
        image.setVisibility(bitmap == null ? View.GONE : View.VISIBLE);
        LinearLayout labels = (LinearLayout)line.getChildAt(1);
        ((TextView)labels.getChildAt(0)).setText(name);
        ((TextView)labels.getChildAt(1)).setText(detail);
        Button action = (Button)line.getChildAt(2);
        action.setText(row.label);
        action.setContentDescription(row.label + ": " + name + ", " + detail);
        action.setEnabled(!pending);
        action.setOnClickListener(v -> request(row.op, row.item.optString("id")));
        return line;
    }
}
