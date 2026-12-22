package cc.nanci.hermes.m1.adapter;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;

/** Optional, room-local public labels. The separately verified memberlist is authoritative. */
final class RoomDisplayNames {
    static final int MAX_BYTES = 1 << 20;

    private RoomDisplayNames() {}

    // Read only the protobuf layout with repeated member messages (field 1),
    // each keyed by username (1) with an optional room display name (2).
    // Never line up parallel name and ID lists by position. Missing, stale or
    // unfamiliar room data leaves ordinary nickname and ID lookup available.
    static Map<String, String> decode(byte[] data, Set<String> roster, String self) {
        if (data == null || data.length == 0 || data.length > MAX_BYTES) return Collections.emptyMap();
        Map<String, String> names = new HashMap<>();
        Set<String> seen = new HashSet<>();
        try {
            ByteBuffer room = ByteBuffer.wrap(data);
            while (room.hasRemaining()) {
                int tag = tag(room);
                if (tag != 10) {
                    skip(room, tag);
                    continue;
                }
                ByteBuffer member = bytes(room);
                String id = null, name = null;
                while (member.hasRemaining()) {
                    int field = tag(member);
                    if (field == 10 && id == null) id = string(member, 128);
                    else if (field == 18 && name == null) name = string(member, 512);
                    else if (field >>> 3 <= 2) throw new IOException();
                    else skip(member, field);
                }
                if (id == null || !seen.add(id)) throw new IOException();
                if (id.equals(self)) continue;
                if (!roster.contains(id)) throw new IOException();
                if (name != null && !name.trim().isEmpty() && name.codePointCount(0, name.length()) <= 128
                        && name.codePoints().noneMatch(Character::isISOControl)) names.put(id, name);
            }
        } catch (IOException invalid) {
            return Collections.emptyMap();
        }
        return names;
    }

    private static String string(ByteBuffer source, int limit) throws IOException {
        ByteBuffer value = bytes(source);
        if (value.remaining() > limit) throw new IOException();
        return StandardCharsets.UTF_8.newDecoder().decode(value).toString();
    }

    private static long varint(ByteBuffer source) throws IOException {
        long value = 0;
        for (int shift = 0; shift < 64 && source.hasRemaining(); shift += 7) {
            int b = source.get() & 255;
            if (shift == 63 && b > 1) throw new IOException();
            value |= (long) (b & 127) << shift;
            if (b < 128) return value;
        }
        throw new IOException();
    }

    private static int tag(ByteBuffer source) throws IOException {
        long tag = varint(source);
        if (tag < 8 || tag > 0xffffffffL) throw new IOException();
        return (int) tag;
    }

    private static int length(ByteBuffer source) throws IOException {
        long length = varint(source);
        if (length < 0 || length > source.remaining()) throw new IOException();
        return (int) length;
    }

    private static ByteBuffer bytes(ByteBuffer source) throws IOException {
        int n = length(source);
        ByteBuffer result = source.slice();
        result.limit(n);
        source.position(source.position() + n);
        return result;
    }

    private static void skip(ByteBuffer source, int tag) throws IOException {
        int size = switch (tag & 7) {
            case 0 -> { varint(source); yield 0; }
            case 1 -> 8;
            case 2 -> length(source);
            case 5 -> 4;
            default -> throw new IOException();
        };
        if (size > source.remaining()) throw new IOException();
        source.position(source.position() + size);
    }
}
