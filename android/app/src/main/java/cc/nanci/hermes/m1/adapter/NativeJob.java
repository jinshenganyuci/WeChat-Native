package cc.nanci.hermes.m1.adapter;

import android.content.Context;
import android.os.Process;
import android.os.SystemClock;
import cc.nanci.hermes.m1.ClonePolicy;
import java.io.File;
import java.io.IOException;

/** A single-use adapter invocation. A receipt-only call cannot submit anything. */
public final class NativeJob {
    // The 3240 media handoff uses signed 32-bit lengths.
    static final long MAX_MEDIA_BYTES = Integer.MAX_VALUE;

    public interface Recorder { void bind(long id) throws Exception; }

    /** An explicit local compatibility failure, raised before a native send. */
    static final class UnsupportedMedia extends IOException {
        UnsupportedMedia(String reason) { super(reason); }
    }

    static final class MediaRoute {
        private enum Submission { OPEN, STARTED, CLOSED }

        private final String requested;
        private String selected;
        private Submission submission = Submission.OPEN;

        MediaRoute(String kind) { selected = requested = kind; }

        synchronized String selected() { return selected; }

        synchronized boolean useFile() {
            if (submission != Submission.OPEN || !isNativeMedia(selected)) return false;
            selected = "file";
            return true;
        }

        synchronized void beginSubmission() throws IOException {
            if (submission != Submission.OPEN) throw new IOException("submission_unavailable");
            submission = Submission.STARTED;
        }

        synchronized boolean submissionStarted() { return submission == Submission.STARTED; }

        // A main-thread dispatch racing this decision must either win the
        // same lock or lose permission to enter WeChat's submission path.
        synchronized boolean closeBeforeSubmission() {
            if (submission == Submission.STARTED) return false;
            submission = Submission.CLOSED;
            return true;
        }

        synchronized boolean matches(String rowKind, boolean receiptOnly) {
            return selected.equals(rowKind)
                    || (receiptOnly && isNativeMedia(requested) && "file".equals(rowKind));
        }

        private static boolean isNativeMedia(String type) {
            return "image".equals(type) || "native_gif".equals(type) || "video".equals(type);
        }
    }

    final Context context;
    final ClassLoader loader;
    final String kind, text, sha256, filename, actionId, target, memberId;
    final File file;
    final long quoteMessageId;
    private final String account;
    private final long deadline, elapsedDeadline;
    private final Recorder recorder;
    private final MediaRoute route;
    private volatile long localId;
    private boolean consumed;

    public NativeJob(Context ctx, String user, String id, String type, String body, File media,
                     String hash, long until, long existing, Recorder reporter) {
        this(ctx, user, id, type, body, media, hash, until, existing, reporter, NativeTarget.FILE_HELPER);
    }

    public NativeJob(Context ctx, String user, String id, String type, String body, File media,
                     String hash, long until, long existing, Recorder reporter, String target) {
        this(ctx, user, id, type, body, media, hash, until, existing, reporter, target, 0);
    }

    public NativeJob(Context ctx, String user, String id, String type, String body, File media,
                     String hash, long until, long existing, Recorder reporter, String target, long quoted) {
        this(ctx, user, id, type, body, media, hash, until, existing, reporter, target, quoted, "");
    }

    public NativeJob(Context ctx, String user, String id, String type, String body, File media,
                     String hash, long until, long existing, Recorder reporter, String target, long quoted,
                     String member) {
        if (!NativeTarget.valid(target)) throw new IllegalArgumentException("invalid_target");
        if ("quote".equals(type) ? quoted <= 0 || NativeTarget.FILE_HELPER.equals(target) || media != null
                                 : quoted != 0) throw new IllegalArgumentException("invalid_reference");
        if (NativeMention.KIND.equals(type) ? media != null || !NativeDirectory.personal(member, user)
                || !NativeTarget.room(target) : !"".equals(member))
            throw new IllegalArgumentException("invalid_mention");
        quoteMessageId=quoted;
        memberId=member;
        this.target=target;
        context=ctx;
        loader=ctx.getClassLoader();
        account=user;
        kind=type;
        route=new MediaRoute(kind);
        text=body;
        actionId=id;
        sha256=hash;
        file=media;
        filename=file==null?"":file.getName();
        localId=existing;
        recorder=reporter;
        deadline=until;
        elapsedDeadline=SystemClock.elapsedRealtime()+Math.min(20000,until-System.currentTimeMillis());
    }

    /** Only enable the new wire shapes after both ends agree on them. */
    public static boolean supported(String kind, boolean phase2) {
        return kind != null && switch (kind) {
            case "text", "image", "native_gif", "file" -> true;
            case "video", "quote" -> phase2;
            default -> false;
        };
    }

    public static boolean supported(String kind, boolean phase2, boolean roomMention) {
        return supported(kind, phase2) || (roomMention && phase2 && NativeMention.KIND.equals(kind));
    }

    public static boolean roomMentionAvailable(ClassLoader loader) {
        return NativeText.mentionAvailable(loader);
    }

    public static String mentionMemberId(String kind, String target, String self, String text, Object value)
            throws IOException {
        return NativeMention.memberId(kind, target, self, text, value);
    }

    public static boolean currentMentionMember(ClassLoader loader, String self, String room, String member,
                                               String text) throws Exception {
        return NativeDirectory.mentionMember(loader, self, room, member, NativeMention.label(text));
    }

    boolean currentMentionMember() throws Exception {
        check();
        return currentMentionMember(loader, account, target, memberId, text);
    }

    public static long mediaLimit(String kind) {
        return switch (kind) {
            case "image", "file", "native_gif", "video" -> MAX_MEDIA_BYTES;
            default -> 0;
        };
    }

    /** Video receipts are checked against the stored native row after upload expiry. */
    public static boolean needsFile(String kind, boolean query) {
        return mediaLimit(kind) > 0 && !(query && "video".equals(kind));
    }

    /** The bridge derives this from a committed inbound event. Never coerce a JSON number. */
    public static long quoteId(String kind, String target, Object value) throws IOException {
        if (!"quote".equals(kind) && value == null) return 0;
        if ("quote".equals(kind) && (NativeTarget.person(target) || NativeTarget.room(target))
                && value instanceof String id && id.matches("[1-9][0-9]{0,18}")) {
            try { return Long.parseLong(id); } catch (NumberFormatException overflow) { /* refuse */ }
        }
        throw new IOException("invalid_reference");
    }

    void check() throws Exception {
        if (!ClonePolicy.acceptsHost(Process.myUid(),context.getPackageName(),
                android.app.Application.getProcessName(),context.getApplicationInfo().uid)
                || account.isEmpty() || !account.equals(NativeAccount.current(loader))
                || System.currentTimeMillis()>=deadline || SystemClock.elapsedRealtime()>=elapsedDeadline) {
            throw new IOException("invalid session");
        }
    }

    void record(long id) throws Exception {
        if (id<=0 || localId!=0 || recorder==null || !route.submissionStarted()) {
            throw new IOException("unexpected native id");
        }
        localId=id;
        recorder.bind(id);
    }

    public long nativeId() { return localId; }

    public boolean closeBeforeSubmission() {
        return recorder != null && localId == 0 && route.closeBeforeSubmission();
    }

    String selectedKind() { return route.selected(); }

    boolean receiptOnly() { return recorder == null; }

    boolean acceptsReceiptKind(String rowKind) { return route.matches(rowKind, receiptOnly()); }

    void beginSubmission() throws IOException { route.beginSubmission(); }

    public synchronized void send() throws Exception {
        if (consumed || localId!=0 || recorder==null) throw new IOException("no permit");
        consumed=true;
        check();
        try {
            switch (kind) {
                case "text", "mention" -> NativeText.send(this);
                case "image" -> NativeImage.send(this);
                case "file" -> NativeFile.send(this);
                case "native_gif" -> GalleryGif.send(this);
                case "video" -> NativeVideo.send(this);
                case "quote" -> NativeQuote.send(this);
                default -> throw new IOException("type");
            }
        } catch (UnsupportedMedia unsupported) {
            if (localId != 0 || Thread.currentThread().isInterrupted()) throw unsupported;
            check();
            if (!route.useFile()) throw unsupported;
            NativeFile.send(this);
        }
    }

    public String receipt() throws Exception {
        return localId>0 ? NativeReceipt.query(this,localId) : "unknown";
    }
}
