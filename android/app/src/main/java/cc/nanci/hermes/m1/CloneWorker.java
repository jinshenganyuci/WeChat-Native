package cc.nanci.hermes.m1;

import android.content.Context;
import android.os.Process;
import android.os.SystemClock;
import android.util.Base64;
import android.util.Log;
import cc.nanci.hermes.m1.adapter.NativeAccount;
import cc.nanci.hermes.m1.adapter.NativeApplications;
import cc.nanci.hermes.m1.adapter.NativeJob;
import cc.nanci.hermes.m1.adapter.NativeMention;
import cc.nanci.hermes.m1.adapter.NativeTarget;
import cc.nanci.hermes.m1.adapter.NativeDirectory;
import cc.nanci.hermes.m1.adapter.NativeInbox;
import cc.nanci.hermes.m1.adapter.NativeTyping;
import cc.nanci.hermes.m1.adapter.NativeFavorites;
import cc.nanci.hermes.m1.adapter.IncomingMedia;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Set;
import org.json.JSONArray;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Arrays;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.json.JSONObject;

/** One low-priority worker in the clone. The ledger, retries and API live outside WeChat. */
final class CloneWorker {
    private static final String TAG="HermesM2";
    private final Context ctx;
    private final File config;
    private final byte[] pin, secret;
    private String user, account, stage="startup";
    private JSONObject binding;
    private boolean phase2, quotedMedia, roomGrants, voiceText, favorites, preSubmitFailure, typing, roomMention, roomMentionBatch;
    private final NativeTyping typingState = new NativeTyping();
    private HookChannel link;

    CloneWorker(Context context,File pair,byte[] data) {
        ctx=context; config=pair;
        pin=Arrays.copyOfRange(data,0,32);
        secret=Arrays.copyOfRange(data,32,64);
    }

    void run() {
        long delay=1000;
        try {
            Thread.sleep(3500);
            while (config.isFile()) {
                try {
                    stage="identity";
                    String current=NativeAccount.current(ctx.getClassLoader());
                    if(current.isEmpty()) throw new IOException("no_login");
                    user=current;
                    Mac mac=Mac.getInstance("HmacSHA256");
                    mac.init(new SecretKeySpec(secret,"HmacSHA256"));
                    account=CloneProbe.hex(mac.doFinal(("m2/u999/"+user).getBytes(StandardCharsets.UTF_8)));
                    stage="connect";
                    try(HookChannel c=new HookChannel(pin,secret)) {
                        link=c;
                        boolean typingAvailable=NativeTyping.available(ctx.getClassLoader());
                        boolean roomMentionAvailable=NativeJob.roomMentionAvailable(ctx.getClassLoader());
                        JSONObject result=c.call(new JSONObject().put("op","hello").put("uid",Process.myUid())
                                .put("m3",true).put("m4",true).put("phase2",true).put("voice_text",true)
                                .put("friend_requests",NativeApplications.available(ctx.getClassLoader(),user))
                                .put("favorites",true).put("typing",typingAvailable).put("room_mention",roomMentionAvailable)
                                .put("room_mention_batch",roomMentionAvailable).put("quoted_media",true)
                                .put("room_grants",true)
                                .put("build",3240).put("account",account));
                        require("bound".equals(result.getString("op")));
                        phase2=Boolean.TRUE.equals(result.opt("phase2"));
                        quotedMedia=phase2 && Boolean.TRUE.equals(result.opt("quoted_media"));
                        roomGrants=phase2 && Boolean.TRUE.equals(result.opt("room_grants"));
                        voiceText=phase2 && Boolean.TRUE.equals(result.opt("voice_text"));
                        favorites=Boolean.TRUE.equals(result.opt("favorites"));
                        preSubmitFailure=Boolean.TRUE.equals(result.opt("pre_submit_failure"));
                        typing=typingAvailable && Boolean.TRUE.equals(result.opt("typing"));
                        roomMention=phase2 && roomMentionAvailable && Boolean.TRUE.equals(result.opt("room_mention"));
                        roomMentionBatch=roomMention && Boolean.TRUE.equals(result.opt("room_mention_batch"));
                        binding=result.getJSONObject("binding");
                        require(account.equals(binding.getString("account_id")) && binding.getLong("binding_epoch")>0);
                        PowerLease.update(ctx,true);
                        Log.i(TAG,"ready lease="+PowerLease.confirmed());
                        delay=1000;
                        while(config.isFile()) {
                            stage="poll";
                            identity();
                            JSONObject task=link.call(message("poll").put("lease",PowerLease.confirmed()));
                            String op=task.getString("op");
                            if("idle".equals(op)) continue;
                            if("friend_requests".equals(op)) {
                                stage="friend_requests";
                                checkBinding(task);
                                String id=task.getString("id");
                                require(id.matches("[a-f0-9]{32}"));
                                identity();
                                JSONObject response=NativeApplications.perform(ctx.getClassLoader(),user,
                                        task.getJSONObject("request"));
                                identity();
                                link.call(message("friend_requests").put("id",id).put("result",response));
                                continue;
                            }
                            if("favorites".equals(op)) {
                                favorites(task);
                                continue;
                            }
                            if("fetch".equals(op)) {
                                fetch(task);
                                continue;
                            }
                            if("typing".equals(op)) {
                                typing(task);
                                continue;
                            }
                            if("directory".equals(op)||"inbox".equals(op)) {
                                read(task,"directory".equals(op));
                                continue;
                            }
                            require("prepare".equals(op)||"query".equals(op));
                            handle(task,"query".equals(op));
                        }
                    } finally {
                        typingState.disconnect();
                        PowerLease.update(ctx,false);
                        link=null;
                    }
                } catch (Exception | LinkageError e) {
                    Log.w(TAG,stage+" unavailable "+e.getClass().getSimpleName());
                }
                if(!config.isFile())break;
                Thread.sleep(delay);
                delay=Math.min(delay*2,30000);
            }
        } catch(InterruptedException stopped) {
            Thread.currentThread().interrupt();
        } finally {
            Arrays.fill(secret,(byte)0);
        }
    }

    private void identity() throws Exception {
        if (!user.equals(NativeAccount.current(ctx.getClassLoader()))) {
            link.call(message("logout"));
            throw new IOException("account changed");
        }
    }
    private static void require(boolean ok) throws IOException {
        if (!ok) throw new IOException("invalid work");
    }
    private JSONObject message(String op) throws Exception {
        return new JSONObject().put("op",op).put("binding",binding).put("account",account);
    }
    private void report(String id,String permit,long local,String state,String reason) throws Exception {
        JSONObject ack=link.call(message("report").put("id",id).put("permit",permit)
                .put("native",local==0?"":Long.toString(local)).put("state",state).put("reason",reason));
        require("recorded".equals(ack.getString("op")));
    }

    private void checkBinding(JSONObject task) throws Exception {
        JSONObject b=task.getJSONObject("binding");
        for(String k:new String[]{"installation_id","ledger_id","binding_epoch","account_id"})
            require(binding.getString(k).equals(b.getString(k)));
    }

    private void read(JSONObject task, boolean directory) throws Exception {
        stage=directory?"directory":"inbox";
        checkBinding(task);
        identity();
        JSONObject answer=message(directory?"page":"incoming");
        try {
            ClassLoader loader=ctx.getClassLoader();
            if(directory) {
                JSONObject page=NativeDirectory.query(loader,user,task.getString("room"),task.getString("q"),
                        task.getString("after"),task.getInt("limit"));
                answer.put("items",page.getJSONArray("items")).put("next_cursor",page.getString("next_cursor"));
            } else {
                JSONArray ids=task.getJSONArray("people");
                Set<String> people=NativeInbox.grants(ids.length(),ids::opt,false);
                Set<String> rooms=Collections.emptySet();
                if(task.has("rooms")) {
                    JSONArray groups=task.getJSONArray("rooms");
                    rooms=NativeInbox.grants(groups.length(),groups::opt,true);
                    require(roomGrants || rooms.isEmpty());
                }
                require(!people.isEmpty() || !rooms.isEmpty());
                JSONObject page=NativeInbox.poll(loader,user,people,rooms,task.getLong("after"),
                        phase2 && Boolean.TRUE.equals(task.opt("phase2")), voiceText,
                        task.opt("owner_id") instanceof String owner ? owner : null);
                answer.put("items",page.getJSONArray("items")).put("after",page.getLong("after"));
            }
        } catch(Exception|LinkageError failure) {
            answer.put("unavailable",true);
            String code=failure.getMessage();
            Log.w(TAG,stage+" unavailable "+(failure instanceof IOException && code!=null &&
                    code.matches("(store|inbox|room)_[a-z_]{2,24}")?code:failure.getClass().getSimpleName()));
        }
        identity();
        require("recorded".equals(link.call(answer).getString("op")));
    }

    private static boolean accepted(JSONObject result) throws Exception {
        String op=result.getString("op");
        require("recorded".equals(op)||"denied".equals(op));
        return "recorded".equals(op);
    }

    private void favorites(JSONObject task) throws Exception {
        stage="favorites";
        checkBinding(task);
        String id=task.getString("id");
        require(favorites && id.matches("[a-f0-9]{32}"));
        identity();
        long start=SystemClock.elapsedRealtime();
        JSONObject result=NativeFavorites.perform(ctx.getClassLoader(),user,task.getJSONObject("request"));
        identity();
        if(accepted(link.call(message("favorites").put("id",id).put("result",result)))) {
            Log.i(TAG,"favorites "+result.optString("state","page")+" elapsed_ms="+(SystemClock.elapsedRealtime()-start));
        }
    }

    private void fetch(JSONObject task) throws Exception {
        stage="fetch";
        checkBinding(task);
        identity();
        String id=task.getString("id");
        String kind=task.getString("kind");
        require(quotedMedia || !task.has("quoted_message_id"));
        require(roomGrants || !task.has("room_grant"));
        require(id.matches("[a-f0-9]{32}"));
        if ("voice".equals(kind)) {
            require(voiceText);
            fetchTranscript(task,id);
            return;
        }
        require(NativeJob.supported(kind,phase2) && NativeJob.mediaLimit(kind)>0);
        String state="unavailable";
        try(IncomingMedia media=IncomingMedia.open(ctx.getClassLoader(),user,task,ctx.getCacheDir())) {
            media.check();
            if(!accepted(link.call(message("attachment").put("id",id).put("state","ready")
                    .put("filename",media.filename).put("mime",media.mime).put("size",media.size)))) return;
            MessageDigest sha=MessageDigest.getInstance("SHA-256");
            byte[] block=new byte[96*1024];
            for(long at=0;at<media.size;) {
                int n=media.read(block,(int)Math.min(block.length,media.size-at));
                sha.update(block,0,n);
                if(!accepted(link.call(message("piece").put("id",id).put("offset",at).put("length",n),
                        block,n))) return;
                at+=n;
            }
            media.complete();
            accepted(link.call(message("finish").put("id",id).put("sha256",CloneProbe.hex(sha.digest()))));
            return;
        } catch(IncomingMedia.Missing missing) {
            state=missing.state;
            if ("unavailable".equals(state)) {
                // Fixed locations only. Never log a native exception message,
                // file name, path, chat, private identifier or media locator.
                StackTraceElement[] trace=missing.getStackTrace();
                if (trace.length>0) {
                    StackTraceElement at=trace[0];
                    Log.w(TAG,"media unavailable origin="+(task.has("quoted_message_id")?"quote":"direct")
                            +" at="+at.getFileName()+":"+at.getLineNumber());
                }
            }
        } catch(Exception|LinkageError problem) {
            // Suppress native filenames, WCDB arguments and message bodies.
            Log.w(TAG,"fetch unavailable "+problem.getClass().getSimpleName());
        }
        identity();
        accepted(link.call(message("attachment").put("id",id).put("state",state)));
    }

    private void typing(JSONObject task) throws Exception {
        stage="typing";
        checkBinding(task);
        Object id=task.opt("id");
        require(id instanceof String key && key.matches("[a-f0-9]{32}"));
        identity();
        String state="unavailable";
        try {
            if(typing && config.isFile() && typingState.submit(ctx,user,task,config::isFile)) state="queued";
        } catch(InterruptedException stop) {
            throw stop;
        } catch(Exception | LinkageError failure) {
            // This optional signal must not interrupt normal messaging. No identifiers or inputs in logs.
            Log.d(TAG,"typing unavailable "+failure.getClass().getSimpleName());
        }
        identity();
        accepted(link.call(message("typing").put("id",id).put("state",state)));
    }

    private void fetchTranscript(JSONObject task,String id) throws Exception {
        stage="transcript";
        long start=SystemClock.elapsedRealtime();
        String state="unavailable", text=null;
        try {
            text=IncomingMedia.transcript(ctx.getClassLoader(),user,task);
            state=text==null?"pending":"ready";
        } catch (Exception | LinkageError failure) {
            // Native failures can contain paths and message content.
            String at="";
            for (StackTraceElement frame : failure.getStackTrace()) {
                if (frame.getClassName().startsWith("cc.nanci.hermes.m1.adapter.")) {
                    at=" at="+frame.getMethodName()+":"+frame.getLineNumber();
                    break;
                }
            }
            Log.w(TAG,"transcript unavailable "+failure.getClass().getSimpleName()+at);
        }
        identity();
        JSONObject answer=message("transcript").put("id",id).put("state",state);
        if (text!=null) answer.put("text",text);
        long elapsed=SystemClock.elapsedRealtime()-start;
        if (accepted(link.call(answer))) {
            Log.i(TAG,"transcript "+state+" first="+Boolean.TRUE.equals(task.opt("start_download"))
                    +" elapsed_ms="+elapsed);
        }
    }

    private NativeMention mention(JSONObject packet,String kind,String target,String text) throws IOException {
        List<Object> batch=null;
        if(packet.has("member_ids")) {
            JSONArray items=packet.optJSONArray("member_ids");
            require(items!=null);
            batch=new ArrayList<>(items.length());
            for(int i=0;i<items.length();i++) batch.add(items.opt(i));
        }
        return NativeMention.parse(kind,target,user,text,packet.opt("member_id"),batch,roomMentionBatch);
    }

    private void handle(JSONObject task,boolean query) throws Exception {
        stage="prepare";
        String id=task.getString("id");
        String target=task.getString("target");
        boolean controlled=!"filehelper".equals(target);
        require(id.matches("[a-f0-9]{48}") && NativeTarget.valid(target)
                && controlled==task.optBoolean("controlled",false));
        checkBinding(task);
        JSONObject content=task.getJSONObject("content");
        String kind=content.getString("type");
        require(NativeJob.supported(kind,phase2,roomMention));
        long quoted=NativeJob.quoteId(kind,target,task.opt("quote_message_id"));
        String sha=content.optString("sha256","");
        long limit=NativeJob.mediaLimit(kind);
        if(limit==0) {
            require(content.opt("text") instanceof String && sha.isEmpty() && !content.has("media_id"));
            if("mention".equals(kind)) require(content.length()==3 && !content.has("sha256"));
        } else {
            require(!content.has("text") && content.opt("sha256") instanceof String && sha.matches("[a-f0-9]{64}"));
        }
        String text=content.optString("text","");
        NativeMention mentions=mention(content,kind,target,text);
        File source=NativeJob.needsFile(kind,query)?download(task,id,sha,limit):null;
        identity();
        final String permit;
        long until=task.getLong("until");
        if(!query) {
            // A short-lived progress notice may expire in transit. Poll again
            // so the daemon can expire it without disconnecting the worker.
            if(System.currentTimeMillis()>=until)return;
            boolean mention=mentions!=null;
            if(mention || controlled && !NativeTarget.room(target)) {
                boolean current=false;
                String reason=mention?"room_member_changed":"not_a_friend";
                try {
                    current=mention?mentions.current(ctx.getClassLoader())
                            :NativeDirectory.friend(ctx.getClassLoader(),user,target);
                } catch (Exception|LinkageError unavailable) {
                    reason="directory_unavailable";
                    Log.w(TAG,mention?"member check unavailable":"friend check unavailable");
                }
                if(!current) {
                    identity();
                    require("recorded".equals(link.call(message("decline").put("id",id)
                            .put("reason",reason)).getString("op")));
                    return;
                }
            }
            JSONObject res=link.call(message("permit").put("id",id));
            if("denied".equals(res.getString("op")))return;
            require("permit".equals(res.getString("op"))&&id.equals(res.getString("id")));
            require(target.equals(res.getString("target")) && controlled==res.getBoolean("controlled"));
            require(quoted==NativeJob.quoteId(kind,target,res.opt("quote_message_id")));
            NativeMention approved=mention(res,kind,target,text);
            require(mentions==null ? approved==null : mentions.matchesPermit(approved));
            permit=res.getString("permit");
        } else permit=task.getString("permit");
        require(permit.matches("[a-f0-9]{48}"));
        long existing=query?Long.parseLong(task.getString("native")):0;
        if(query)require(existing>0);
        NativeJob job=new NativeJob(ctx,user,id,kind,text,source,sha,
                query?System.currentTimeMillis()+20000:until,existing,
                query?null:local -> report(id,permit,local,"submitting",""),target,quoted,mentions);
        String result="unknown";
        stage=query?"receipt":"submit";
        try {
            if(!query)job.send();
            stage="receipt";
            if(job.nativeId()>0) {
                for(int delay : query?new int[]{0}:new int[]{180,450,900,1500}) {
                    if(delay>0)Thread.sleep(delay);
                    result=job.receipt();
                    if(!"unknown".equals(result)) break;
                }
            }
        } catch (Exception | LinkageError problem) {
            result="unknown";
            Throwable cause=problem;
            for(int i=0;i<4&&cause.getCause()!=null;i++)cause=cause.getCause();
            String location="";
            for(StackTraceElement frame:problem.getStackTrace()){
                if(frame.getClassName().startsWith("cc.nanci.hermes.m1.")){
                    location=frame.getFileName()+"#"+frame.getLineNumber();break;
                }
            }
            Log.w(TAG,stage+" "+kind+" "+cause.getClass().getSimpleName()+" "+location);
        }
        String reason="";
        if(!query && job.closeBeforeSubmission() && preSubmitFailure) {
            result="failed";
            reason="pre_submit_failed";
        } else if("unknown".equals(result)) {
            reason=job.nativeId()>0?"pending_evidence":"native_id_missing";
        }
        stage="record";
        identity();
        report(id,permit,job.nativeId(),result,reason);
        Log.i(TAG,(query?"checked ":"send ")+kind+" "+result+" id_bound="+(job.nativeId()>0)
                +" reason="+reason);
    }

    private File download(JSONObject task,String id,String sha,long limit) throws Exception {
        String name=task.getString("filename");
        long size=task.getLong("size");
        require(size>0 && size<=limit && name.length()>0
                && !name.equals(".")&&!name.equals("..")&&!name.contains("/")&&!name.contains("\\"));
        File root=new File(ctx.getCacheDir().getCanonicalFile(),"hermes-m2");
        require(root.equals(root.getCanonicalFile()));
        File dir=new File(root,id);
        require((dir.mkdirs()||dir.isDirectory()) && dir.equals(dir.getCanonicalFile()));
        File file=new File(dir,name);
        require(file.equals(file.getCanonicalFile()));
        if(file.exists()) {
            require(file.isFile() && file.length()==size);
            try(FileInputStream in=new FileInputStream(file)) {
                MessageDigest check=MessageDigest.getInstance("SHA-256");
                byte[] buf=new byte[65536];int n;
                while((n=in.read(buf))>0)check.update(buf,0,n);
                require(sha.equals(CloneProbe.hex(check.digest())));
            }
            return file;
        }
        File tmp=File.createTempFile("part-",".tmp",dir);
        try {
            MessageDigest hash=MessageDigest.getInstance("SHA-256");
            try(FileOutputStream out=new FileOutputStream(tmp)) {
                for(long at=0;at<size;){
                    JSONObject chunk=link.call(message("chunk").put("id",id).put("offset",at));
                    require("chunk".equals(chunk.getString("op")));
                    byte[] bytes=Base64.decode(chunk.getString("bytes"),Base64.NO_WRAP);
                    require(bytes.length>0 && bytes.length<=96*1024 && at+bytes.length<=size);
                    out.write(bytes);
                    hash.update(bytes);
                    at+=bytes.length;
                }
                out.getFD().sync();
            }
            require(sha.equals(CloneProbe.hex(hash.digest())) && tmp.renameTo(file));
        } finally {tmp.delete();}
        return file;
    }
}
