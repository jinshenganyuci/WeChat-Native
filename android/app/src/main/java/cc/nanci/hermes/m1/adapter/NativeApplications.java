package cc.nanci.hermes.m1.adapter;

import java.lang.reflect.Proxy;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import org.json.JSONArray;
import org.json.JSONObject;

/** 8.0.81 build 3240. Read the active clone's inbox; all writes go through WeChat.
 * The verify ticket never crosses the Hook boundary, even for an approved request. */
public final class NativeApplications {
    private NativeApplications() {}
    private static final String TABLE=" FROM fmessage_msginfo ";
    private static final String ROW="SELECT rowid,svrId,talker,encryptTalker,msgContent,createTime,type,isSend,isContactDeleted"+TABLE;
    private static final String CONTACT="SELECT type,conRemark FROM rcontact WHERE username=? LIMIT 1";
    private static final String BASE="com.tencent.mm.modelbase.";
    private static final String STORAGE="com.tencent.mm.storage.";
    private static final String CORE="o61.i9";
    private static final int PAGE=12;

    private static Object field(Object obj,String name) throws Exception {
        return obj.getClass().getField(name).get(obj);
    }
    private static String string(Object obj,String name) throws Exception {
        Object s=field(obj,name);
        return s instanceof String ? (String)s : "";
    }
    private static Object singleton(ClassLoader cl,String type,String name) throws Exception {
        return cl.loadClass(type).getMethod(name).invoke(null);
    }
    static String digest(String self,String id,String user) throws Exception {
        byte[] bytes=MessageDigest.getInstance("SHA-256")
                .digest((self+"\n"+id+"\n"+user).getBytes(StandardCharsets.UTF_8));
        StringBuilder out=new StringBuilder();
        for (int i=0;i<5;i++) out.append(Integer.toHexString(256+(bytes[i]&255)).substring(1));
        return out.toString();
    }
    static boolean incoming(long type,long direction,long deleted,long server) {
        return type==1 && (direction==0 || direction==2) && deleted==0 && server!=0;
    }
    static String clean(String text,int limit) {
        StringBuilder out=new StringBuilder();
        text.codePoints().filter(c -> !Character.isISOControl(c) && Character.getType(c)!=Character.FORMAT
                && (!Character.isSpaceChar(c) || c==' ')).limit(limit).forEach(out::appendCodePoint);
        return out.toString().trim();
    }
    private static long last(ClassLoader cl,String self) throws Exception {
        return CurrentStore.read(cl,self,"SELECT rowid"+TABLE+"ORDER BY rowid DESC LIMIT 1",
                new String[0],rows -> rows.next()?rows.number(0):0L);
    }
    public static boolean available(ClassLoader cl,String self) {
        try {
            // Probe only metadata and API signatures. Do not open a request.
            last(cl,self);
            CurrentStore.read(cl,self,ROW+"LIMIT 0",new String[0], rows -> true);
            Class<?> msg=cl.loadClass(STORAGE+"h9");
            msg.getMethod("f",String.class);
            for(String key:new String[]{"a","c","f","h","t","w","x","z"}) msg.getField(key);
            Class<?> scene=cl.loadClass("kg5.r3");
            scene.getConstructor(int.class,String.class,String.class,int.class,String.class,int.class,
                    List.class,cl.loadClass("ci5.ij5"));
            scene.getMethod("J");
            Class<?> queue=cl.loadClass(BASE+"t1"), listener=cl.loadClass(BASE+"u0");
            for(String op:new String[]{"a","q"}) queue.getMethod(op,int.class,listener);
            queue.getMethod("g",cl.loadClass(BASE+"o1"));
            cl.loadClass(CORE).getMethod("e");
            cl.loadClass(CORE).getMethod("b");
            cl.loadClass("o61.f").getMethod("r");
            cl.loadClass(STORAGE+"l4").getMethod("m",String.class);
            cl.loadClass(STORAGE+"a4").getMethod("Y0");
            cl.loadClass("o61.e2").getMethod("u0",cl.loadClass(STORAGE+"a4"),String.class);
            return true;
        } catch(Exception | LinkageError e) {return false;}
    }
    private static final class Row {
        final long local,server,created;
        final boolean incoming;
        final String talker,encrypted,xml;
        Row(CurrentStore.Rows rows) throws Exception {
            local=rows.number(0);server=rows.number(1);talker=rows.text(2);encrypted=rows.text(3);
            xml=rows.text(4);created=rows.number(5);
            incoming=incoming(rows.number(6),rows.number(7),rows.number(8),server);
        }
    }
    private static final class Request {
        final Row row;
        final String user,ticket,nick,note,room,code;
        final int scene;
        Request(ClassLoader cl,String self,Row r) throws Exception {
            row=r;
            Object msg=cl.loadClass(STORAGE+"h9").getMethod("f",String.class).invoke(null,r.xml);
            user=string(msg,"a");ticket=string(msg,"t");room=string(msg,"z");
            String encrypted=string(msg,"x");
            if(user.isEmpty() || user.equals(self) || ticket.isEmpty() || user.contains("\n")
                    || !(user.equals(r.talker) || user.equals(r.encrypted)
                    || (!encrypted.isEmpty() && encrypted.equals(r.encrypted)))
                    || (int)field(msg,"w")!=2) throw new IllegalArgumentException();
            scene=(int)field(msg,"h");
            nick=clean(string(msg,"c"),96);note=clean(string(msg,"f"),350);
            code=digest(self,Long.toString(r.server),user);
        }
        JSONObject info() throws Exception {
            return new JSONObject().put("code",code).put("row",row.local).put("nickname",nick)
                    .put("message",note).put("scene",scene).put("created",row.created);
        }
    }
    private static boolean current(ClassLoader cl,String self,Row row) throws Exception {
        return CurrentStore.read(cl,self,"SELECT rowid"+TABLE+"WHERE talker=? ORDER BY rowid DESC LIMIT 1",
                new String[]{row.talker},rows -> rows.next() && rows.number(0)==row.local);
    }
    private static String remark(ClassLoader cl,String self,String user) throws Exception {
        return CurrentStore.read(cl,self,CONTACT,new String[]{user},rows ->
            rows.next() && (rows.number(0)&9)==1 ? rows.text(1) : null);
    }
    private static JSONObject result(String state) throws Exception {
        return new JSONObject().put("state",state);
    }
    private static List<Row> read(ClassLoader cl,String self,long after,boolean exact) throws Exception {
        return CurrentStore.read(cl,self,ROW+(exact?"WHERE rowid=?":"WHERE rowid>? ORDER BY rowid LIMIT "+PAGE),
                new String[]{Long.toString(after)},rows -> {
                    List<Row> list=new ArrayList<>();
                    while(rows.next()) list.add(new Row(rows));
                    return list;
                });
    }
    private static Request parse(ClassLoader cl,String self,Row r) throws Exception {
        if(r.xml.isEmpty() || r.xml.length()>65536 || !current(cl,self,r)) return null;
        try {return new Request(cl,self,r);}
        catch(IllegalArgumentException | NullPointerException invalid) {return null;}
    }
    private static JSONObject scan(ClassLoader cl,String self,long after) throws Exception {
        JSONArray list=new JSONArray();
        long end=last(cl,self);
        if(after<0 || after>end) after=end;
        for(Row row:read(cl,self,after,false)) {
            after=row.local;
            if(!row.incoming) continue;
            Request r=parse(cl,self,row);
            if(r!=null && remark(cl,self,r.user)==null && remark(cl,self,row.talker)==null) list.put(r.info());
        }
        return result("page").put("items",list).put("after",after).put("more",end>after);
    }

    // Match the callback to the exact scene instance, never to a different
    // simultaneous verify request (including one opened in the WeChat UI).
    private static String accept(ClassLoader cl,CurrentStore.Login login,Request r) throws Exception {
        Class<?> scene=cl.loadClass("kg5.r3"),listener=cl.loadClass(BASE+"u0"),queue=cl.loadClass(BASE+"t1");
        Object op=scene.getConstructor(int.class,String.class,String.class,int.class,String.class,int.class,
                List.class,cl.loadClass("ci5.ij5")).newInstance(3,r.user,r.ticket,r.scene,r.room,0,null,null);
        Object q=singleton(cl,CORE,"e");
        CountDownLatch done=new CountDownLatch(1);
        boolean[] success={false};
        Object cb=Proxy.newProxyInstance(cl,new Class<?>[]{listener},(obj,m,args)->{
            switch(m.getName()) {
                case "hashCode":return System.identityHashCode(obj);
                case "equals":return args[0]==obj;
                case "toString":return "WeChatRequestListener";
                case "onSceneEnd":
                    if(args[3]==op) {
                        success[0]=(int)args[0]==0 && (int)args[1]==0;
                        done.countDown();
                    }
            }
            return null;
        });
        queue.getMethod("a",int.class,listener).invoke(q,137,cb);
        try {
            if(!login.valid() || !current(cl,login.user,r.row)) return "";
            if(!Boolean.TRUE.equals(queue.getMethod("g",cl.loadClass(BASE+"o1")).invoke(q,op))) return "";
            if(!done.await(8,TimeUnit.SECONDS) || !login.valid()) return null;
            if(!success[0]) return "";
            String target=(String)scene.getMethod("J").invoke(op);
            return target==null || target.isEmpty()?r.user:target;
        } finally {
            queue.getMethod("q",int.class,listener).invoke(q,137,cb);
        }
    }
    private static JSONObject finish(ClassLoader cl,CurrentStore.Login login,String target,String note) throws Exception {
        JSONObject accepted=result("accepted").put("target",target);
        if(note.isEmpty()) return accepted;
        try {
            for(int i=0;i<12 && remark(cl,login.user,target)==null;i++) Thread.sleep(180);
            String old=remark(cl,login.user,target);
            if(old==null || !login.valid()) return accepted;
            if(!note.equals(old)) {
                Object storage=cl.loadClass("o61.f").getMethod("r").invoke(singleton(cl,CORE,"b"));
                Object contact=cl.loadClass(STORAGE+"l4").getMethod("m",String.class).invoke(storage,target);
                if(contact==null || !target.equals(contact.getClass().getMethod("Y0").invoke(contact))
                        || !login.valid()) return accepted;
                cl.loadClass("o61.e2").getMethod("u0",cl.loadClass(STORAGE+"a4"),String.class)
                        .invoke(null,contact,note);
            }
            for(int i=0;i<5;i++) {
                if(note.equals(remark(cl,login.user,target))) return accepted.put("state","remarked");
                Thread.sleep(100);
            }
        } catch(Exception | LinkageError error) {return accepted;}
        return accepted;
    }
    public static JSONObject perform(ClassLoader cl,String self,JSONObject cmd) throws Exception {
        try {
            String mode=cmd.getString("mode");
            if("scan".equals(mode)) return scan(cl,self,cmd.getLong("after"));
            CurrentStore.Login login=new CurrentStore.Login(cl,self);
            if(!login.valid()) return result("unavailable");
            String note=cmd.optString("remark","");
            if("remark".equals(mode)) {
                String target=cmd.getString("target");
                if(!NativeDirectory.personal(target,self) || remark(cl,self,target)==null) return result("unavailable");
                return finish(cl,login,target,note);
            }
            if(!"approve".equals(mode)) return result("unavailable");
            List<Row> found=read(cl,self,cmd.getLong("row"),true);
            if(found.size()!=1 || !found.get(0).incoming) return result("stale");
            Request r=parse(cl,self,found.get(0));
            if(r==null || !r.code.equals(cmd.getString("code")) || remark(cl,self,r.user)!=null
                    || remark(cl,self,r.row.talker)!=null) return result("stale");
            String id=accept(cl,login,r);
            if(id==null) return result("unknown");
            if(id.isEmpty()) return result("rejected");
            if(!NativeDirectory.personal(id,self)) return result("accepted");
            return finish(cl,login,id,note);
        } catch(Exception | LinkageError error) {return result("unknown");}
    }
}
