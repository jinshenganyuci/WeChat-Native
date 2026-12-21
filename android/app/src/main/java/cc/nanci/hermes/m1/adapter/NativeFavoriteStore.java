package cc.nanci.hermes.m1.adapter;

import android.app.Application;
import android.database.Cursor;
import android.os.Looper;
import android.os.Process;
import cc.nanci.hermes.m1.ClonePolicy;
import java.io.File;
import java.io.IOException;
import java.lang.reflect.Method;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import org.json.JSONArray;
import org.json.JSONObject;

/** Read only, bound to the native Favorites service and the clone's current 3240 account. */
final class NativeFavoriteStore {
    private static final int SCAN_LIMIT = 32;
    private static final int LIST_BLOB_LIMIT = 96 * 1024;
    private static final int DETAIL_BLOB_LIMIT = 256 * 1024;
    private static final String VISIBLE = "itemStatus>0 AND (starType IS NULL OR starType!=2)";
    private static final String TYPE_SET = "1,2,3,4,5,8,14,16,18";

    private NativeFavoriteStore() {}

    static JSONObject query(CurrentStore.Login login, JSONObject request) throws Exception {
        if (!"query".equals(request.opt("mode"))) throw new IOException("favorite_bad_query");
        String id = option(request, "id");
        String after = option(request, "after");
        String filter = option(request, "kind");
        String q = option(request, "q");
        int limit = 10;
        Object requestedLimit = request.opt("limit");
        if (requestedLimit != null) {
            if (!(requestedLimit instanceof Integer || requestedLimit instanceof Long)
                    || ((Number) requestedLimit).longValue() < 1 || ((Number) requestedLimit).longValue() > 20) {
                throw new IOException("favorite_bad_query");
            }
            limit = ((Number) requestedLimit).intValue();
        }
        if (!q.isEmpty() && (q.isBlank() || !q.equals(bounded(q, 128, false)))) {
            throw new IOException("favorite_bad_query");
        }
        boolean detail = !id.isEmpty();
        String predicate = VISIBLE + " AND localId>0 AND updateTime>=0";
        String order = " ORDER BY updateTime DESC,localId DESC";
        List<String> args = new ArrayList<>(3);
        Boundary last = null;
        if (detail) {
            if (!after.isEmpty() || !filter.isEmpty() || !q.isEmpty() || requestedLimit != null) {
                throw new IOException("favorite_bad_query");
            }
            idNumber(id);
            predicate += " AND localId=?";
            args.add(id);
            order = "";
        } else {
            predicate += typeFilter(filter);
            if (!after.isEmpty()) {
                last = boundary(after);
                predicate += " AND (updateTime<? OR (updateTime=? AND localId<?))";
                args.add(Long.toString(last.time));
                args.add(Long.toString(last.time));
                args.add(Long.toString(last.id));
            }
        }

        String needle = q.toLowerCase(Locale.ROOT);
        String sql = projection(detail) + " WHERE " + predicate + order + " LIMIT "
                + (detail ? 2 : SCAN_LIMIT + 1);
        String stage = "favorite_store";
        try {
            Store store = new Store(login);
            stage = "favorite_read";
            JSONArray items = new JSONArray();
            boolean more = false;
            try (Cursor cursor = store.query(sql, args.toArray(new String[0]))) {
                for (int scanned = 0; cursor.moveToNext(); scanned++) {
                    if (Thread.currentThread().isInterrupted()) throw new IOException();
                    if (!detail && (scanned == SCAN_LIMIT || items.length() == limit)) {
                        more = true;
                        break;
                    }
                    Row row = store.row(cursor);
                    if (detail && (row.id != idNumber(id) || items.length() != 0)
                            || !detail && last != null && !last.precedes(row.time, row.id)) {
                        throw new IOException();
                    }
                    last = new Boundary(row.time, row.id);
                    if (row.fields.matches(needle)) items.put(row.json(detail));
                }
            }
            stage = "favorite_identity";
            store.recheck();
            JSONObject page = new JSONObject().put("items", items);
            if (more && last != null) page.put("next_cursor", last.encode());
            return page;
        } catch (Exception | LinkageError unavailable) {
            // Native errors may carry paths or arguments, and must never leave the clone.
            throw new IOException(stage);
        }
    }

    /** Lookup for write verification. Duplicate or deleted source IDs are ambiguous. */
    static JSONObject find(CurrentStore.Login login, String sourceId) throws Exception {
        if (sourceId == null || sourceId.isEmpty() || !sourceId.equals(bounded(sourceId, 192, false))) {
            throw new IOException("favorite_bad_source");
        }
        String stage = "favorite_store";
        try {
            Store store = new Store(login);
            stage = "favorite_receipt";
            Row row = null;
            try (Cursor cursor = store.query(projection(true) + " WHERE sourceId COLLATE BINARY=? LIMIT 2",
                    new String[]{sourceId})) {
                if (cursor.moveToNext()) {
                    if (cursor.getLong(4) <= 0 || cursor.getLong(6) == 2) throw new IOException();
                    row = store.row(cursor);
                    if (cursor.moveToNext()) throw new IOException();
                }
            }
            stage = "favorite_identity";
            store.recheck();
            return row == null ? null : row.json(true);
        } catch (Exception | LinkageError unavailable) {
            throw new IOException(stage);
        }
    }

    private static String projection(boolean detail) {
        return "SELECT localId,type,updateTime,id,itemStatus,CASE WHEN length(favProto)<="
                + (detail ? DETAIL_BLOB_LIMIT : LIST_BLOB_LIMIT)
                + " THEN favProto END,starType FROM FavItemInfo";
    }

    private static final class Store {
        final CurrentStore.Login login;
        final Class<?> contract, serviceType, storageType;
        final Method serviceLookup, storageLookup, dbLookup, dbPath, rawQuery;
        final Object service, storage, db;
        final Decoder decoder;

        Store(CurrentStore.Login login) throws Exception {
            this.login = login;
            if (login == null || Process.myUid() != 99910355 || !ClonePolicy.PACKAGE.equals(Application.getProcessName())
                    || Looper.myLooper() == Looper.getMainLooper()
                    || Thread.currentThread().isInterrupted() || !login.valid()) throw new IOException();
            ClassLoader loader = login.loader;
            contract = loader.loadClass("xg2.x6");
            serviceType = loader.loadClass("com.tencent.mm.plugin.fav.n");
            storageType = loader.loadClass("xg2.v5");
            Class<?> dbType = loader.loadClass("el5.k0");
            serviceLookup = loader.loadClass("dn5.n0").getMethod("c", Class.class);
            storageLookup = serviceType.getMethod("qk");
            dbLookup = storageType.getMethod("v2");
            dbPath = dbType.getMethod("getPath");
            rawQuery = dbType.getMethod("f", String.class, String[].class, int.class);
            service = serviceLookup.invoke(null, contract);
            if (!serviceType.isInstance(service)) throw new IOException();
            storage = storageLookup.invoke(service);
            if (!storageType.isInstance(storage)) throw new IOException();
            db = dbLookup.invoke(storage);
            if (!dbType.isInstance(db)) throw new IOException();
            decoder = new Decoder(loader);
            recheck();
        }

        void recheck() throws Exception {
            if (Thread.currentThread().isInterrupted() || !login.valid()
                    || service != serviceLookup.invoke(null, contract) || storage != storageLookup.invoke(service)
                    || db != dbLookup.invoke(storage) || !owned(login.main, (String) dbPath.invoke(db))) {
                throw new IOException();
            }
        }

        Cursor query(String sql, String[] args) throws Exception {
            Object result = rawQuery.invoke(db, sql, args, 2);
            if (!(result instanceof Cursor cursor)) throw new IOException();
            boolean valid = false;
            try {
                // Legacy WCDB catches SQL errors and returns a zero-column sentinel cursor.
                valid = cursor.getColumnCount() == 7;
            } finally {
                if (!valid) cursor.close();
            }
            if (!valid) throw new IOException();
            return cursor;
        }

        Row row(Cursor cursor) throws Exception {
            long id = cursor.getLong(0);
            long time = cursor.getLong(2);
            long status = cursor.getLong(4);
            if (id <= 0 || time < 0 || status <= 0) throw new IOException();
            String kind = kind(cursor.getInt(1));
            byte[] blob = cursor.getBlob(5);
            Fields fields;
            try {
                fields = decoder.fields(blob, kind);
            } catch (ReflectiveOperationException | RuntimeException invalid) {
                // A malformed individual protobuf still has useful type and timestamp metadata.
                fields = new Fields("", "", "");
            }
            return new Row(id, time, kind, status == 10 && cursor.getLong(3) > 0, fields);
        }
    }

    static boolean owned(String main, String path) {
        if (path == null) return false;
        String normalized = new File(path).getPath(); // Native provider can include a doubled separator.
        return CurrentStore.owned(main, normalized) && normalized.endsWith("/enFavorite.db");
    }

    static long idNumber(String value) throws IOException {
        try {
            long id = Long.parseLong(value);
            if (id > 0 && Long.toString(id).equals(value)) return id;
        } catch (NumberFormatException invalid) {
            // IDs are canonical, positive decimal signed 64-bit integers.
        }
        throw new IOException("favorite_bad_query");
    }

    static Boundary boundary(String value) throws IOException {
        if (value.length() <= 39 && value.matches("(0|[1-9][0-9]{0,18}):[1-9][0-9]{0,18}")) {
            int colon = value.indexOf(':');
            String time = value.substring(0, colon);
            return new Boundary("0".equals(time) ? 0 : idNumber(time), idNumber(value.substring(colon + 1)));
        }
        throw new IOException("favorite_bad_query");
    }

    record Boundary(long time, long id) {
        boolean precedes(long nextTime, long nextId) {
            return time > nextTime || time == nextTime && id > nextId;
        }
        String encode() { return time + ":" + id; }
    }

    private record Row(long id, long time, String kind, boolean synced, Fields fields) {
        JSONObject json(boolean detail) throws Exception {
            JSONObject item = new JSONObject().put("id", Long.toString(id)).put("kind", kind)
                    .put("updated_ms", time).put("synced", synced);
            if (!fields.title.isEmpty()) item.put("title", fields.title);
            if (!fields.text.isEmpty()) item.put("text", bounded(fields.text, detail ? 4000 : 240, true));
            if (!fields.url.isEmpty()) item.put("url", fields.url);
            return item;
        }
    }

    private static String option(JSONObject request, String key) throws IOException {
        Object value = request.opt(key);
        if (value == null) return "";
        if (value instanceof String option) return option;
        throw new IOException("favorite_bad_query");
    }

    static String kind(int type) {
        return switch (type) {
            case 1 -> "text";
            case 2 -> "image";
            case 3 -> "voice";
            case 4, 16 -> "video";
            case 5 -> "link";
            case 8 -> "file";
            case 14 -> "chat";
            case 18 -> "note";
            default -> "other";
        };
    }

    static String typeFilter(String kind) throws IOException {
        return switch (kind) {
            case "" -> "";
            case "text" -> " AND type=1";
            case "image" -> " AND type=2";
            case "voice" -> " AND type=3";
            case "video" -> " AND type IN (4,16)";
            case "link" -> " AND type=5";
            case "file" -> " AND type=8";
            case "chat" -> " AND type=14";
            case "note" -> " AND type=18";
            case "other" -> " AND (type IS NULL OR type NOT IN (" + TYPE_SET + "))";
            default -> throw new IOException("favorite_bad_query");
        };
    }

    record Fields(String title, String text, String url) {
        boolean matches(String lowerNeedle) {
            return lowerNeedle.isEmpty() || title.toLowerCase(Locale.ROOT).contains(lowerNeedle)
                    || text.toLowerCase(Locale.ROOT).contains(lowerNeedle)
                    || url.toLowerCase(Locale.ROOT).contains(lowerNeedle);
        }
    }

    private static final class Decoder {
        final Class<?> record;
        final Method parse;

        Decoder(ClassLoader loader) throws Exception {
            record = loader.loadClass("ci5.ws0");
            parse = record.getMethod("parseFrom", byte[].class);
        }

        Fields fields(byte[] blob, String kind) throws ReflectiveOperationException {
            if (blob == null || blob.length == 0) return new Fields("", "", "");
            Object value = parse.invoke(record.getConstructor().newInstance(), (Object) blob);
            return describe(value, kind);
        }
    }

    static Fields describe(Object value, String kind) throws ReflectiveOperationException {
        if (value == null || "other".equals(kind)) return new Fields("", "", "");
        String title = textField(value, "q");
        String text = textField(value, "s");
        String url = "";
        if ("text".equals(kind)) {
            return new Fields(bounded(title, 200, false), bounded(text, 4000, true), "");
        }
        Object attachments = field(value, "f");
        List<?> list = attachments instanceof List<?> entries ? entries : List.of();
        if ("note".equals(kind) || "chat".equals(kind)) {
            StringBuilder collected = new StringBuilder();
            int fragments = 0;
            for (Object entry : list) {
                if (++fragments > 128 || collected.length() >= 8000) break;
                Object type = field(entry, "I");
                if (!(type instanceof Integer number) || number != 1) continue;
                String line = bounded(textField(entry, "f"), 4000, true);
                if (line.isEmpty()) continue;
                if (collected.length() != 0) collected.append('\n');
                collected.append(line);
            }
            if (!collected.isEmpty()) text = collected.toString();
        } else {
            Object first = list.isEmpty() ? null : list.get(0);
            if ("link".equals(kind)) {
                Object web = field(value, "m");
                url = safeUrl(textField(web, "h"));
                if (url.isEmpty()) url = safeUrl(textField(field(value, "d"), "y"));
                title = firstText(textField(web, "d"), title, textField(first, "d"));
                text = firstText(textField(web, "f"), text, textField(first, "f"));
            } else {
                title = firstText(title, textField(first, "d"));
                text = firstText(text, textField(first, "f"));
            }
        }
        return new Fields(bounded(title, 200, false), bounded(text, 4000, true), url);
    }

    private static Object field(Object object, String name) throws ReflectiveOperationException {
        return object == null ? null : object.getClass().getField(name).get(object);
    }

    private static String textField(Object object, String name) throws ReflectiveOperationException {
        Object value = field(object, name);
        return value instanceof String text ? text : "";
    }

    private static String firstText(String... alternatives) {
        for (String value : alternatives) if (!value.isBlank()) return value;
        return "";
    }

    static String bounded(String value, int max, boolean multiline) {
        if (value.length() <= max && value.chars().allMatch(c -> c >= 32 && c < 127)) return value;
        StringBuilder clean = new StringBuilder(Math.min(value.length(), max));
        for (int pos = 0, count = 0; pos < value.length() && count < max; ) {
            int cp = value.codePointAt(pos);
            pos += Character.charCount(cp);
            if (cp >= Character.MIN_SURROGATE && cp <= Character.MAX_SURROGATE) cp = 0xfffd;
            if (Character.isISOControl(cp) && !(multiline && (cp == '\n' || cp == '\r' || cp == '\t'))) {
                if (cp == '\n' || cp == '\r' || cp == '\t') cp = ' ';
                else continue;
            }
            clean.appendCodePoint(cp);
            count++;
        }
        return clean.toString();
    }

    static String safeUrl(String raw) {
        if (raw.length() > 2048 || !raw.equals(bounded(raw, 2048, false))
                || raw.getBytes(StandardCharsets.UTF_8).length > 2048
                || raw.codePoints().anyMatch(c -> Character.isWhitespace(c) || Character.isSpaceChar(c))) return "";
        try {
            URI uri = new URI(raw);
            return ("http".equals(uri.getScheme()) || "https".equals(uri.getScheme()))
                    && uri.getHost() != null && uri.getRawUserInfo() == null ? raw : "";
        } catch (java.net.URISyntaxException invalid) {
            return "";
        }
    }
}
