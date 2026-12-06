#define _POSIX_C_SOURCE 200809L
#include <sqlite3ext.h>
SQLITE_EXTENSION_INIT1
#include "ttl_platform.h"
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <limits.h>
#include <stdint.h>

#define POLL_MS 100
#define BATCH 100
#define AUDIT_RETENTION 604800
#define AUDIT_SCHEMA "CREATE TABLE IF NOT EXISTS main._ttl_audit(" \
 "id INTEGER PRIMARY KEY AUTOINCREMENT,table_name TEXT NOT NULL,row_id BLOB NOT NULL," \
 "expires_at INTEGER NOT NULL,deleted_at INTEGER NOT NULL);" \
 "CREATE INDEX IF NOT EXISTS main._ttl_audit_retention ON _ttl_audit(deleted_at);"
#define FINGERPRINT_SCHEMA "CREATE TABLE IF NOT EXISTS main._ttl_schema(" \
 "name TEXT PRIMARY KEY,table_sql TEXT NOT NULL,pk_type TEXT NOT NULL," \
 "insert_sql TEXT NOT NULL,delete_sql TEXT NOT NULL,update_sql TEXT NOT NULL);"
#define SCHEMA "CREATE TABLE IF NOT EXISTS main._ttl_tables(" \
 "name TEXT PRIMARY KEY, pk TEXT NOT NULL, token TEXT NOT NULL UNIQUE);" \
 "CREATE TABLE IF NOT EXISTS main._ttl_entries(" \
 "table_name TEXT NOT NULL,row_id BLOB NOT NULL,set_at INTEGER NOT NULL," \
 "ttl_seconds INTEGER NOT NULL,expires_at INTEGER NOT NULL," \
 "PRIMARY KEY(table_name,row_id));" \
 "CREATE INDEX IF NOT EXISTS main._ttl_due ON _ttl_entries(expires_at,table_name,row_id);" \
 "CREATE TABLE IF NOT EXISTS main._ttl_config(name TEXT PRIMARY KEY,value INTEGER NOT NULL);"

typedef struct Worker Worker;
struct Worker {
    char *path;
    ttl_thread thread;
    ttl_mutex lock;
    ttl_cond wake;
    int stop, refs;
    sqlite3_int64 last_check;
    int last_rc;
    unsigned long failures;
    Worker *next;
};
typedef struct {
    sqlite3 *db;
    Worker *worker;
    int refs;
} Context;

static ttl_mutex registry_lock = TTL_MUTEX_INITIALIZER;
static Worker *workers;
static TTL_THREAD_LOCAL int internal_connection;
/* Signature expected by sqlite3_auto_extension. */
static int initialize(sqlite3 *db,char **err,const sqlite3_api_routines *api);

static int exec(sqlite3 *db, const char *sql) {
    return sqlite3_exec(db, sql, NULL, NULL, NULL);
}

static sqlite3_int64 now(void) { return (sqlite3_int64)time(NULL); }

static int has_table(sqlite3 *db,const char *name) {
    sqlite3_stmt *s = NULL;
    int rc = sqlite3_prepare_v2(db,
        "SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?1", -1, &s, NULL);
    if(rc==SQLITE_OK) {sqlite3_bind_text(s,1,name,-1,SQLITE_TRANSIENT);rc=sqlite3_step(s);}
    sqlite3_finalize(s);
    return rc==SQLITE_ROW ? 1 : rc==SQLITE_DONE ? 0 : -rc;
}

static int has_registry(sqlite3 *db) { return has_table(db,"_ttl_tables"); }

/* SQLite applies the INT affinity rule before CHAR/CLOB/TEXT. Keep
   exact INTEGER and BLOB support; allow declarations with TEXT affinity
   such as Django's CHAR(32) and VARCHAR(100). */
static int contains_type(const char *type,const char *part) {
    size_t n=strlen(part);
    for(;*type;type++) {
        if(!sqlite3_strnicmp(type,part,(int)n)) return 1;
    }
    return 0;
}

static int supported_key_type(const char *type) {
    if(!type) return 0;
    if(!sqlite3_stricmp(type,"INTEGER") || !sqlite3_stricmp(type,"BLOB")) return 1;
    if(contains_type(type,"INT")) return 0;
    return contains_type(type,"CHAR") || contains_type(type,"CLOB") ||
           contains_type(type,"TEXT");
}

/* Only explicitly named, single-column INTEGER, text-affinity or BLOB primary keys. */
static int table_pk(sqlite3 *db, const char *name, char **out) {
    sqlite3_stmt *s = NULL;
    int rc, count = 0;
    *out = NULL;
    if (!name || !*name || !sqlite3_strnicmp(name, "_ttl_", 5) ||
        !sqlite3_strnicmp(name, "sqlite_", 7)) return SQLITE_MISUSE;
    rc = sqlite3_prepare_v2(db,
      "SELECT p.name,p.type,p.pk FROM pragma_table_info(?1,'main') p "
      "WHERE EXISTS(SELECT 1 FROM main.sqlite_schema WHERE name=?1 AND type='table' "
      "AND upper(substr(ltrim(sql),1,20)) NOT LIKE 'CREATE VIRTUAL TABLE%')", -1, &s, NULL);
    if (rc == SQLITE_OK) sqlite3_bind_text(s,1,name,-1,SQLITE_TRANSIENT);
    while (rc == SQLITE_OK && (rc = sqlite3_step(s)) == SQLITE_ROW) {
        if (sqlite3_column_int(s,2)) {
            count++;
            const char *type = (const char *)sqlite3_column_text(s,1);
            if (count == 1 && supported_key_type(type))
                *out = sqlite3_mprintf("%s", sqlite3_column_text(s,0));
        }
        rc = SQLITE_OK;
    }
    sqlite3_finalize(s);
    if (rc == SQLITE_DONE && count == 1 && *out) return SQLITE_OK;
    sqlite3_free(*out); *out = NULL;
    return rc == SQLITE_DONE ? SQLITE_MISMATCH : rc;
}

/* Triggers are the lifetime marker; dropping the table drops its markers.
   A rename, missing trigger or changed primary key fails closed. */
static int validate_markers(sqlite3 *db, const char *table, const char *pk, const char *token) {
    char *actual = NULL;
    int rc = table_pk(db, table, &actual);
    if (rc != SQLITE_OK) return rc;
    if (strcmp(actual, pk)) rc = SQLITE_SCHEMA;
    sqlite3_free(actual);
    if (rc != SQLITE_OK) return rc;
    sqlite3_stmt *s = NULL;
    rc = sqlite3_prepare_v2(db,
      "SELECT count(*) FROM main.sqlite_schema WHERE type='trigger' AND tbl_name=?1 "
      "AND name IN (?2||'_i',?2||'_d',?2||'_u')", -1, &s, NULL);
    if (rc == SQLITE_OK) {
        sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT);
        sqlite3_bind_text(s,2,token,-1,SQLITE_TRANSIENT);
        rc = sqlite3_step(s);
        rc = (rc == SQLITE_ROW && sqlite3_column_int(s,0)==3) ? SQLITE_OK : SQLITE_SCHEMA;
    }
    sqlite3_finalize(s);
    return rc;
}

/* Store exact schema SQL, not a hash: SQLite may rewrite it after ALTER.
   Primary-key type and trigger bodies are identity invariants; other table
   definition changes can be reviewed without automatically rebinding. */
#define FINGERPRINT_SELECT "SELECT ?1," \
 "(SELECT sql FROM main.sqlite_schema WHERE type='table' AND name=?1)," \
 "(SELECT type FROM pragma_table_info(?1,'main') WHERE name=?2)," \
 "(SELECT sql FROM main.sqlite_schema WHERE type='trigger' AND name=?3||'_i' AND tbl_name=?1)," \
 "(SELECT sql FROM main.sqlite_schema WHERE type='trigger' AND name=?3||'_d' AND tbl_name=?1)," \
 "(SELECT sql FROM main.sqlite_schema WHERE type='trigger' AND name=?3||'_u' AND tbl_name=?1)"

static void bind_identity(sqlite3_stmt *s,const char *table,const char *pk,const char *token) {
    sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT);
    sqlite3_bind_text(s,2,pk,-1,SQLITE_TRANSIENT);
    sqlite3_bind_text(s,3,token,-1,SQLITE_TRANSIENT);
}

static int capture_schema(sqlite3 *db,const char *table,const char *pk,const char *token) {
    int rc=exec(db,FINGERPRINT_SCHEMA);
    sqlite3_stmt *s=NULL;
    if(rc==SQLITE_OK) rc=sqlite3_prepare_v2(db,
        "INSERT OR REPLACE INTO main._ttl_schema " FINGERPRINT_SELECT,-1,&s,NULL);
    if(rc==SQLITE_OK){bind_identity(s,table,pk,token);rc=sqlite3_step(s);}
    sqlite3_finalize(s);
    return rc==SQLITE_DONE?SQLITE_OK:rc;
}

static int validate_schema(sqlite3 *db,const char *table,const char *pk,const char *token,
                           const char **warning) {
    if(warning) *warning=NULL;
    int rc=validate_markers(db,table,pk,token);
    if(rc!=SQLITE_OK) return rc;
    int exists=has_table(db,"_ttl_schema");
    if(exists<0) return -exists;
    if(!exists) {
        if(warning) *warning="No accepted schema fingerprint; review and accept explicitly";
        return SQLITE_OK;
    }
    sqlite3_stmt *s=NULL;
    rc=sqlite3_prepare_v2(db,
       "WITH current_schema(name,table_sql,pk_type,insert_sql,delete_sql,update_sql) AS ("
       FINGERPRINT_SELECT ") SELECT previous.name,"
       "previous.pk_type IS current_schema.pk_type AND "
       "previous.insert_sql IS current_schema.insert_sql AND "
       "previous.delete_sql IS current_schema.delete_sql AND "
       "previous.update_sql IS current_schema.update_sql,"
       "previous.table_sql IS current_schema.table_sql "
       "FROM current_schema LEFT JOIN main._ttl_schema previous USING(name)",-1,&s,NULL);
    if(rc==SQLITE_OK){bind_identity(s,table,pk,token);rc=sqlite3_step(s);}
    if(rc==SQLITE_ROW) {
        if(sqlite3_column_type(s,0)==SQLITE_NULL) {
            if(warning) *warning="No accepted schema fingerprint; review and accept explicitly";
            rc=SQLITE_OK;
        } else if(!sqlite3_column_int(s,1)) rc=SQLITE_SCHEMA;
        else {
            if(warning && !sqlite3_column_int(s,2)) *warning="Table definition changed; review and accept explicitly";
            rc=SQLITE_OK;
        }
    }
    sqlite3_finalize(s);
    return rc;
}

static int validate(sqlite3 *db,const char *table,const char *pk,const char *token) {
    return validate_schema(db,table,pk,token,NULL);
}

/* Old prototype databases without a config table use defaults. */
static int read_config(sqlite3 *db,const char *name,int fallback,int *value) {
    *value=fallback;
    int exists=has_table(db,"_ttl_config");
    if(exists<=0) return -exists;
    sqlite3_stmt *s=NULL;
    int rc=sqlite3_prepare_v2(db,"SELECT value FROM main._ttl_config WHERE name=?1",-1,&s,NULL);
    if(rc==SQLITE_OK){sqlite3_bind_text(s,1,name,-1,SQLITE_TRANSIENT);rc=sqlite3_step(s);}
    if(rc==SQLITE_ROW) {
        sqlite3_int64 n=sqlite3_column_int64(s,0);
        if(sqlite3_column_type(s,0)!=SQLITE_INTEGER || n<0 || n>INT_MAX) rc=SQLITE_RANGE;
        else { *value=(int)n; rc=SQLITE_OK; }
    } else if(rc==SQLITE_DONE) rc=SQLITE_OK;
    sqlite3_finalize(s);
    return rc;
}

static int config_value(sqlite3 *db,const char *name,int fallback) {
    int value;
    return read_config(db,name,fallback,&value)==SQLITE_OK?value:fallback;
}

static int prune_audit(sqlite3 *db,int batch) {
    int retention;
    int rc=read_config(db,"audit_retention_seconds",AUDIT_RETENTION,&retention);
    if(rc!=SQLITE_OK) return rc;
    if(!retention) return SQLITE_OK;
    int exists=has_table(db,"_ttl_audit");
    if(exists<=0) return -exists;
    sqlite3_stmt *s=NULL;
    rc=sqlite3_prepare_v2(db,"SELECT 1 FROM main._ttl_audit WHERE deleted_at<=?1 LIMIT 1",-1,&s,NULL);
    if(rc==SQLITE_OK){sqlite3_bind_int64(s,1,now()-retention);rc=sqlite3_step(s);}
    sqlite3_finalize(s);
    if(rc==SQLITE_DONE) return SQLITE_OK;
    if(rc!=SQLITE_ROW) return rc;
    rc=exec(db,"BEGIN IMMEDIATE");
    if(rc!=SQLITE_OK) return rc;
    rc=read_config(db,"audit_retention_seconds",AUDIT_RETENTION,&retention);
    if(rc==SQLITE_OK && retention) {
        rc=sqlite3_prepare_v2(db,
          "DELETE FROM main._ttl_audit WHERE id IN (SELECT id FROM main._ttl_audit "
          "WHERE deleted_at<=?1 ORDER BY deleted_at,id LIMIT ?2)",-1,&s,NULL);
        if(rc==SQLITE_OK){sqlite3_bind_int64(s,1,now()-retention);sqlite3_bind_int(s,2,batch);rc=sqlite3_step(s);}
        sqlite3_finalize(s);
        if(rc==SQLITE_DONE) rc=SQLITE_OK;
    }
    if(rc==SQLITE_OK) rc=exec(db,"COMMIT");
    if(rc!=SQLITE_OK) exec(db,"ROLLBACK");
    return rc;
}

static int log_delete(sqlite3 *db,const char *table,sqlite3_value *id,sqlite3_int64 expires) {
    sqlite3_stmt *s=NULL;
    int rc=sqlite3_prepare_v2(db,
      "INSERT INTO main._ttl_audit(table_name,row_id,expires_at,deleted_at) VALUES(?1,?2,?3,?4)",-1,&s,NULL);
    if(rc==SQLITE_OK){
        sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT);sqlite3_bind_value(s,2,id);
        sqlite3_bind_int64(s,3,expires);sqlite3_bind_int64(s,4,now());rc=sqlite3_step(s);
    }
    sqlite3_finalize(s);
    return rc==SQLITE_DONE?(sqlite3_changes(db)==1?SQLITE_OK:SQLITE_CONSTRAINT):rc;
}

static int sweep(sqlite3 *db,int batch) {
    int exists=has_registry(db);
    if(exists<=0) return -exists;
    int prune_rc=prune_audit(db,batch);
    if(prune_rc!=SQLITE_OK) return prune_rc;
    /* Avoid taking the writer lock when no work is due. Recheck under the
       write transaction so a concurrent renewal cannot race deletion. */
    sqlite3_stmt *due = NULL;
    int rc = sqlite3_prepare_v2(db,
      "SELECT 1 FROM main._ttl_entries WHERE expires_at<=?1 LIMIT 1",-1,&due,NULL);
    if(rc==SQLITE_OK){sqlite3_bind_int64(due,1,now());rc=sqlite3_step(due);}
    sqlite3_finalize(due);
    if(rc==SQLITE_DONE) return SQLITE_OK;
    if(rc!=SQLITE_ROW) return rc;
    rc = exec(db, "BEGIN IMMEDIATE");
    if (rc != SQLITE_OK) return rc;
    int audit=0;
    rc=read_config(db,"audit",0,&audit);
    if(rc!=SQLITE_OK || audit>1){exec(db,"ROLLBACK");return rc==SQLITE_OK?SQLITE_RANGE:rc;}
    sqlite3_int64 cutoff = now();
    for (int i=0; i<batch; i++) {
        sqlite3_stmt *s = NULL;
        rc = sqlite3_prepare_v2(db,
          "SELECT e.table_name,e.row_id,t.pk,t.token,e.expires_at FROM main._ttl_entries e "
          "LEFT JOIN main._ttl_tables t ON t.name=e.table_name "
          "WHERE expires_at<=?1 ORDER BY expires_at,table_name,row_id LIMIT 1", -1,&s,NULL);
        if (rc == SQLITE_OK) { sqlite3_bind_int64(s,1,cutoff); rc=sqlite3_step(s); }
        if (rc == SQLITE_DONE) { sqlite3_finalize(s); rc=SQLITE_OK; break; }
        if (rc != SQLITE_ROW) { sqlite3_finalize(s); break; }
        char *table=sqlite3_mprintf("%s",sqlite3_column_text(s,0));
        sqlite3_value *id=sqlite3_value_dup(sqlite3_column_value(s,1));
        char *pk=sqlite3_column_type(s,2)==SQLITE_NULL ? NULL : sqlite3_mprintf("%s",sqlite3_column_text(s,2));
        char *token=sqlite3_column_type(s,3)==SQLITE_NULL ? NULL : sqlite3_mprintf("%s",sqlite3_column_text(s,3));
        sqlite3_int64 expires=sqlite3_column_int64(s,4);
        sqlite3_finalize(s);
        rc=table && pk && token && id ? validate(db,table,pk,token) : SQLITE_SCHEMA;
        if (rc==SQLITE_OK) {
            char *sql=sqlite3_mprintf("DELETE FROM main.\"%w\" WHERE \"%w\"=?1",table,pk);
            rc=sql ? sqlite3_prepare_v2(db,sql,-1,&s,NULL) : SQLITE_NOMEM;
            sqlite3_free(sql);
            if (rc==SQLITE_OK) { sqlite3_bind_value(s,1,id); rc=sqlite3_step(s); }
            sqlite3_finalize(s);
            int deleted=rc==SQLITE_DONE && sqlite3_changes(db)>0;
            if (rc==SQLITE_DONE) {
                /* A BEFORE DELETE trigger can use RAISE(IGNORE). Don't
                   silently clear the deadline if the target survives. */
                sql=sqlite3_mprintf("SELECT 1 FROM main.\"%w\" WHERE \"%w\"=?1",table,pk);
                rc=sql ? sqlite3_prepare_v2(db,sql,-1,&s,NULL) : SQLITE_NOMEM;
                sqlite3_free(sql);
                if(rc==SQLITE_OK){sqlite3_bind_value(s,1,id);rc=sqlite3_step(s);}
                sqlite3_finalize(s);
                if(rc==SQLITE_ROW) rc=SQLITE_CONSTRAINT;
            }
            if(rc==SQLITE_DONE && deleted && audit) {
                rc=log_delete(db,table,id,expires);
                if(rc==SQLITE_OK) rc=SQLITE_DONE;
            }
            if (rc==SQLITE_DONE) {
                rc=sqlite3_prepare_v2(db,
                    "DELETE FROM main._ttl_entries WHERE table_name=?1 AND row_id=?2",-1,&s,NULL);
                if (rc==SQLITE_OK) {
                    sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT);
                    sqlite3_bind_value(s,2,id); rc=sqlite3_step(s);
                }
                sqlite3_finalize(s);
                if (rc==SQLITE_DONE) rc=SQLITE_OK;
            }
        }
        sqlite3_free(table); sqlite3_free(pk); sqlite3_free(token); sqlite3_value_free(id);
        if (rc!=SQLITE_OK) break;
    }
    if (rc==SQLITE_OK) rc=exec(db,"COMMIT");
    if (rc!=SQLITE_OK) exec(db,"ROLLBACK");
    return rc;
}

static TTL_THREAD_RETURN TTL_THREAD_CALL run_worker(void *arg) {
    Worker *w=arg;
    sqlite3 *db=NULL;
    internal_connection=1;
    int rc=SQLITE_ERROR;
    ttl_mutex_lock(&w->lock);
    while (!w->stop) {
        ttl_mutex_unlock(&w->lock);
        if(!db) {
            rc=sqlite3_open_v2(w->path,&db,SQLITE_OPEN_READWRITE|SQLITE_OPEN_FULLMUTEX,NULL);
            if(rc==SQLITE_OK){
                sqlite3_busy_timeout(db,100);
                rc=exec(db,"PRAGMA foreign_keys=ON; PRAGMA recursive_triggers=ON");
            }
            if(rc!=SQLITE_OK){sqlite3_close(db);db=NULL;}
        }
        int poll=rc==SQLITE_OK ? config_value(db,"poll_interval_ms",POLL_MS) : POLL_MS;
        int batch=rc==SQLITE_OK ? config_value(db,"batch_size",BATCH) : BATCH;
        if(poll<10 || poll>60000) poll=POLL_MS;
        if(batch<1 || batch>10000) batch=BATCH;
        int result=rc==SQLITE_OK ? sweep(db,batch) : rc;
        ttl_mutex_lock(&w->lock);
        w->last_rc=result;
        if (result==SQLITE_OK) { w->last_check=now(); w->failures=0; }
        else if(w->failures<ULONG_MAX) w->failures++;
        if (w->stop) break;
        /* Avoid a tight error loop while keeping recovery responsive. */
        if(result!=SQLITE_OK && poll<1000){
            unsigned long delay=100UL << (w->failures>4?4:w->failures);
            if(delay>(unsigned long)poll) poll=(int)delay;
        }
        ttl_cond_wait_ms(&w->wake,&w->lock,poll);
    }
    ttl_mutex_unlock(&w->lock);
    sqlite3_close(db);
    return TTL_THREAD_RESULT;
}

static int start(Context *c) {
    if(c->worker) return SQLITE_OK;
    const char *path=sqlite3_db_filename(c->db,"main");
    if(!path || !*path || sqlite3_db_readonly(c->db,"main")!=0 || !sqlite3_threadsafe())
        return SQLITE_MISUSE;
    ttl_mutex_lock(&registry_lock);
    Worker *w=workers;
    while(w && strcmp(w->path,path)) w=w->next;
    if(w) { w->refs++; c->worker=w; ttl_mutex_unlock(&registry_lock); return SQLITE_OK; }
    w=calloc(1,sizeof(*w));
    if(!w) { ttl_mutex_unlock(&registry_lock); return SQLITE_NOMEM; }
    w->path=sqlite3_mprintf("%s",path);
    if(!w->path) { free(w); ttl_mutex_unlock(&registry_lock); return SQLITE_NOMEM; }
    if(ttl_mutex_init(&w->lock)) {
        sqlite3_free(w->path); free(w); ttl_mutex_unlock(&registry_lock); return SQLITE_ERROR;
    }
    if(ttl_cond_init(&w->wake)) {
        ttl_mutex_destroy(&w->lock);
        sqlite3_free(w->path); free(w); ttl_mutex_unlock(&registry_lock); return SQLITE_ERROR;
    }
    w->refs=1;
    if(ttl_thread_create(&w->thread,run_worker,w)) {
        ttl_cond_destroy(&w->wake); ttl_mutex_destroy(&w->lock);
        sqlite3_free(w->path); free(w); ttl_mutex_unlock(&registry_lock); return SQLITE_ERROR;
    }
    w->next=workers; workers=w; c->worker=w;
    ttl_mutex_unlock(&registry_lock);
    return SQLITE_OK;
}
static void release(void *ptr) {
    Context *c=ptr;
    if(--c->refs) return;
    ttl_mutex_lock(&registry_lock);
    Worker *w=c->worker;
    if(w && --w->refs==0) {
        Worker **p=&workers;
        while(*p!=w) p=&(*p)->next;
        *p=w->next;
        ttl_mutex_lock(&w->lock); w->stop=1;
        ttl_cond_signal(&w->wake); ttl_mutex_unlock(&w->lock);
        ttl_thread_join(w->thread);
        ttl_cond_destroy(&w->wake); ttl_mutex_destroy(&w->lock);
        sqlite3_free(w->path); free(w);
    }
    ttl_mutex_unlock(&registry_lock);
    free(c);
}

static void error(sqlite3_context *ctx,int rc,const char *msg) {
    sqlite3_result_error(ctx,msg,-1);
    sqlite3_result_error_code(ctx,rc);
}

static void json_string(sqlite3_str *out,const char *value) {
    sqlite3_str_appendchar(out,1,'"');
    for(const unsigned char *p=(const unsigned char *)value;*p;p++){
        if(*p=='"' || *p=='\\'){sqlite3_str_appendchar(out,1,'\\');sqlite3_str_appendchar(out,1,(char)*p);}
        else if(*p<32) sqlite3_str_appendf(out,"\\u%04x",(unsigned)*p);
        else sqlite3_str_appendchar(out,1,(char)*p);
    }
    sqlite3_str_appendchar(out,1,'"');
}

static void validate_all(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    (void)argc;(void)v;
    Context *c=sqlite3_user_data(ctx);
    int exists=has_registry(c->db);
    if(exists==0){sqlite3_result_text(ctx,"[]",-1,SQLITE_STATIC);return;}
    if(exists<0){error(ctx,-exists,"Cannot read TTL registry");return;}
    sqlite3_str *out=sqlite3_str_new(c->db);
    sqlite3_str_appendchar(out,1,'[');
    sqlite3_stmt *s=NULL;
    int rc=sqlite3_prepare_v2(c->db,"SELECT name,pk,token FROM main._ttl_tables ORDER BY name",-1,&s,NULL);
    int count=0;
    while(rc==SQLITE_OK && (rc=sqlite3_step(s))==SQLITE_ROW){
        const char *table=(const char *)sqlite3_column_text(s,0);
        const char *pk=(const char *)sqlite3_column_text(s,1);
        const char *token=(const char *)sqlite3_column_text(s,2);
        const char *warning=NULL;
        int valid=validate_schema(c->db,table,pk,token,&warning);
        if(valid!=SQLITE_OK || warning){
            if(count++) sqlite3_str_appendchar(out,1,',');
            sqlite3_str_appendall(out,"{\"table\":");
            json_string(out,table);
            sqlite3_str_appendall(out,",\"status\":");
            json_string(out,valid==SQLITE_OK?"warning":"error");
            sqlite3_str_appendall(out,",\"message\":");
            json_string(out,valid==SQLITE_OK?warning:"Registered primary key, table identity or trigger definition is invalid");
            sqlite3_str_appendchar(out,1,'}');
        }
        rc=SQLITE_OK;
    }
    sqlite3_finalize(s);
    sqlite3_str_appendchar(out,1,']');
    char *result=sqlite3_str_finish(out);
    if(!result){sqlite3_result_error_nomem(ctx);return;}
    if(rc!=SQLITE_DONE){sqlite3_free(result);error(ctx,rc,"Cannot read TTL registry");return;}
    sqlite3_result_text(ctx,result,-1,sqlite3_free);
}

static void accept_schema(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    (void)argc;
    Context *c=sqlite3_user_data(ctx);
    const char *table=(const char *)sqlite3_value_text(v[0]);
    if(!table){error(ctx,SQLITE_MISUSE,"Expected registered table");return;}
    int rc=exec(c->db,"SAVEPOINT ttl_accept_schema");
    if(rc!=SQLITE_OK){error(ctx,rc,"Could not begin schema acceptance");return;}
    sqlite3_stmt *s=NULL;
    rc=sqlite3_prepare_v2(c->db,"SELECT pk,token FROM main._ttl_tables WHERE name=?1",-1,&s,NULL);
    if(rc==SQLITE_OK){sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT);rc=sqlite3_step(s);}
    if(rc==SQLITE_ROW){
        const char *pk=(const char *)sqlite3_column_text(s,0);
        const char *token=(const char *)sqlite3_column_text(s,1);
        rc=validate(c->db,table,pk,token);
        if(rc==SQLITE_OK) rc=capture_schema(c->db,table,pk,token);
    }else if(rc==SQLITE_DONE) rc=SQLITE_NOTFOUND;
    sqlite3_finalize(s);
    if(rc==SQLITE_OK) rc=exec(c->db,"RELEASE ttl_accept_schema");
    if(rc!=SQLITE_OK){
        exec(c->db,"ROLLBACK TO ttl_accept_schema; RELEASE ttl_accept_schema");
        error(ctx,rc,"Cannot accept an invalid TTL registration");
    }else sqlite3_result_int(ctx,1);
}

static void enable(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    (void)argc;
    Context *c=sqlite3_user_data(ctx);
    sqlite3 *db=c->db;
    const char *table=(const char *)sqlite3_value_text(v[0]);
    char *pk=NULL;
    int rc=table_pk(db,table,&pk);
    if(rc!=SQLITE_OK) { error(ctx,rc,"TTL requires an ordinary table with a single INTEGER, text-affinity or BLOB PRIMARY KEY"); return; }
    rc=start(c);
    if(rc!=SQLITE_OK) { sqlite3_free(pk); error(ctx,rc,"TTL requires a writable file database and worker thread"); return; }
    rc=exec(db,"SAVEPOINT ttl_enable");
    if(rc!=SQLITE_OK) { sqlite3_free(pk); error(ctx,rc,"could not start TTL registration"); return; }
    rc=exec(db,SCHEMA);
    sqlite3_stmt *s=NULL;
    if(rc==SQLITE_OK) rc=sqlite3_prepare_v2(db,
        "SELECT pk,token FROM main._ttl_tables WHERE name=?1",-1,&s,NULL);
    if(rc==SQLITE_OK) { sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT); rc=sqlite3_step(s); }
    if(rc==SQLITE_ROW) {
        rc=validate(db,table,(const char *)sqlite3_column_text(s,0),(const char *)sqlite3_column_text(s,1));
        sqlite3_finalize(s);
    } else if(rc==SQLITE_DONE) {
        sqlite3_finalize(s);
        unsigned char rnd[16]; char token[38]="_ttl_";
        sqlite3_randomness(16,rnd);
        const char *hex="0123456789abcdef";
        for(int i=0;i<16;i++){ token[5+i*2]=hex[rnd[i]>>4]; token[6+i*2]=hex[rnd[i]&15]; }
        token[37]=0;
        char *sql=sqlite3_mprintf(
          "INSERT INTO main._ttl_tables VALUES(%Q,%Q,%Q);"
          "CREATE TRIGGER main.\"%w_i\" AFTER INSERT ON \"%w\" BEGIN "
          "DELETE FROM _ttl_entries WHERE table_name=%Q AND row_id IS +new.\"%w\" COLLATE BINARY; END;"
          "CREATE TRIGGER main.\"%w_d\" AFTER DELETE ON \"%w\" BEGIN "
          "DELETE FROM _ttl_entries WHERE table_name=%Q AND row_id IS +old.\"%w\" COLLATE BINARY; END;"
          "CREATE TRIGGER main.\"%w_u\" AFTER UPDATE ON \"%w\" WHEN +old.\"%w\" COLLATE BINARY IS NOT +new.\"%w\" COLLATE BINARY BEGIN "
          "DELETE FROM _ttl_entries WHERE table_name=%Q AND (row_id IS +old.\"%w\" COLLATE BINARY OR row_id IS +new.\"%w\" COLLATE BINARY); END;",
          table,pk,token,token,table,table,pk,token,table,table,pk,
          token,table,pk,pk,table,pk,pk);
        rc=sql ? exec(db,sql) : SQLITE_NOMEM;
        sqlite3_free(sql);
        if(rc==SQLITE_OK) rc=capture_schema(db,table,pk,token);
    } else sqlite3_finalize(s);
    sqlite3_free(pk);
    if(rc==SQLITE_OK) rc=exec(db,"RELEASE ttl_enable");
    if(rc!=SQLITE_OK) {
        exec(db,"ROLLBACK TO ttl_enable; RELEASE ttl_enable");
        error(ctx,rc,"TTL registration failed"); return;
    }
    sqlite3_result_int(ctx,1);
}

static void set_ttl(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    Context *c=sqlite3_user_data(ctx); sqlite3 *db=c->db;
    const char *table=(const char *)sqlite3_value_text(v[0]);
    int keytype=sqlite3_value_type(v[1]);
    if(!table || (keytype!=SQLITE_INTEGER && keytype!=SQLITE_TEXT && keytype!=SQLITE_BLOB) ||
       (argc==3 && sqlite3_value_type(v[2])!=SQLITE_INTEGER)) {
        error(ctx,SQLITE_MISMATCH,"expected table, INTEGER/TEXT/BLOB key, and integer TTL"); return;
    }
    sqlite3_value *id=NULL;
    sqlite3_int64 t=now(), ttl=argc==3?sqlite3_value_int64(v[2]):0;
    if(argc==3 && ((ttl>0 && t>INT64_MAX-ttl) || (ttl<0 && t<INT64_MIN-ttl))) {
        error(ctx,SQLITE_RANGE,"TTL deadline overflow"); return;
    }
    sqlite3_stmt *s=NULL;
    int rc=exec(db,"SAVEPOINT ttl_set");
    if(rc!=SQLITE_OK){error(ctx,rc,"could not begin TTL update");return;}
    rc=sqlite3_prepare_v2(db,"SELECT pk,token FROM main._ttl_tables WHERE name=?1",-1,&s,NULL);
    if(rc==SQLITE_OK) { sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT); rc=sqlite3_step(s); }
    char *pk=NULL;
    if(rc==SQLITE_ROW) {
        pk=sqlite3_mprintf("%s",sqlite3_column_text(s,0));
        rc=pk ? validate(db,table,pk,(const char *)sqlite3_column_text(s,1)) : SQLITE_NOMEM;
    } else if(rc==SQLITE_DONE) rc=SQLITE_NOTFOUND;
    sqlite3_finalize(s);
    s=NULL;
    if(rc==SQLITE_OK) {
        /* Resolve the actual stored key using the table's affinity and
           collation. Store that value, not the caller's possibly equivalent
           spelling or storage class. */
        char *sql=sqlite3_mprintf("SELECT \"%w\" FROM main.\"%w\" WHERE \"%w\"=?1",pk,table,pk);
        rc=sql ? sqlite3_prepare_v2(db,sql,-1,&s,NULL) : SQLITE_NOMEM;
        sqlite3_free(sql);
        if(rc==SQLITE_OK){sqlite3_bind_value(s,1,v[1]);rc=sqlite3_step(s);}
        if(rc==SQLITE_ROW) {
            int ty=sqlite3_column_type(s,0);
            if(ty!=SQLITE_INTEGER && ty!=SQLITE_TEXT && ty!=SQLITE_BLOB) rc=SQLITE_MISMATCH;
            else { id=sqlite3_value_dup(sqlite3_column_value(s,0)); rc=id?SQLITE_OK:SQLITE_NOMEM; }
        } else if(rc==SQLITE_DONE && argc==2) {
            id=sqlite3_value_dup(v[1]); rc=id?SQLITE_OK:SQLITE_NOMEM;
        } else if(rc==SQLITE_DONE) rc=SQLITE_NOTFOUND;
        sqlite3_finalize(s); s=NULL;
    }
    /* Old prototype databases had INTEGER affinity on the metadata key.
       Do not let that silently coerce numeric-looking TEXT keys. */
    if(rc==SQLITE_OK && sqlite3_value_type(id)!=SQLITE_INTEGER) {
        rc=sqlite3_prepare_v2(db,"SELECT type FROM pragma_table_info('_ttl_entries','main') WHERE name='row_id'",-1,&s,NULL);
        if(rc==SQLITE_OK) rc=sqlite3_step(s);
        if(rc==SQLITE_ROW) {
            const char *type=(const char *)sqlite3_column_text(s,0);
            rc=type && !sqlite3_stricmp(type,"BLOB") ? SQLITE_OK : SQLITE_MISMATCH;
        } else if(rc==SQLITE_DONE) rc=SQLITE_SCHEMA;
        sqlite3_finalize(s); s=NULL;
    }
    sqlite3_free(pk);
    if(rc==SQLITE_OK) rc=start(c);
    if(rc==SQLITE_OK) {
        const char *sql=argc==3 ?
          "INSERT INTO main._ttl_entries VALUES(?1,?2,?3,?4,?5) ON CONFLICT(table_name,row_id) DO UPDATE SET set_at=excluded.set_at,ttl_seconds=excluded.ttl_seconds,expires_at=excluded.expires_at" :
          "DELETE FROM main._ttl_entries WHERE table_name=?1 AND row_id=?2";
        rc=sqlite3_prepare_v2(db,sql,-1,&s,NULL);
        if(rc==SQLITE_OK){
            sqlite3_bind_text(s,1,table,-1,SQLITE_TRANSIENT); sqlite3_bind_value(s,2,id);
            if(argc==3){sqlite3_bind_int64(s,3,t);sqlite3_bind_int64(s,4,ttl);sqlite3_bind_int64(s,5,t+ttl);}
            rc=sqlite3_step(s);
        }
        sqlite3_finalize(s);
    }
    sqlite3_value_free(id);
    if(rc==SQLITE_DONE) rc=exec(db,"RELEASE ttl_set");
    if(rc==SQLITE_OK) sqlite3_result_int(ctx,1);
    else {
        exec(db,"ROLLBACK TO ttl_set; RELEASE ttl_set");
        error(ctx,rc,"TTL set/clear failed: check registration, key type, row existence and metadata schema");
    }
}

/* Keep the registration cursor active throughout the lookup: this pins
   one SQLite read snapshot even when the caller is in autocommit mode.
   No savepoint, write transaction or worker activity is needed to read TTL. */
static void read_ttl(sqlite3_context *ctx,sqlite3_value **v,int alive) {
    Context *c=sqlite3_user_data(ctx);
    sqlite3 *db=c->db;
    const char *table=(const char *)sqlite3_value_text(v[0]);
    int keytype=sqlite3_value_type(v[1]);
    if(!table || (keytype!=SQLITE_INTEGER && keytype!=SQLITE_TEXT && keytype!=SQLITE_BLOB)) {
        error(ctx,SQLITE_MISMATCH,"expected table and INTEGER/TEXT/BLOB key");
        return;
    }

    sqlite3_stmt *registration=NULL,*row=NULL,*deadline=NULL,*type=NULL;
    int rc=sqlite3_prepare_v2(db,
        "SELECT pk,token FROM main._ttl_tables WHERE name=?1",-1,&registration,NULL);
    if(rc==SQLITE_OK) rc=sqlite3_bind_text(registration,1,table,-1,SQLITE_TRANSIENT);
    if(rc==SQLITE_OK) rc=sqlite3_step(registration);
    if(rc==SQLITE_DONE) rc=SQLITE_NOTFOUND;
    if(rc!=SQLITE_ROW) goto done;
    const char *pk=(const char *)sqlite3_column_text(registration,0);
    const char *token=(const char *)sqlite3_column_text(registration,1);
    rc=pk && token ? validate(db,table,pk,token) : SQLITE_SCHEMA;
    if(rc!=SQLITE_OK) goto done;

    /* Find the exact stored key, using the table's affinity and collation.
       Metadata compares the stored key by binary identity, not the spelling
       or storage class of the argument. */
    char *sql=sqlite3_mprintf("SELECT \"%w\" FROM main.\"%w\" WHERE \"%w\"=?1",pk,table,pk);
    rc=sql ? sqlite3_prepare_v2(db,sql,-1,&row,NULL) : SQLITE_NOMEM;
    sqlite3_free(sql);
    if(rc==SQLITE_OK) rc=sqlite3_bind_value(row,1,v[1]);
    if(rc==SQLITE_OK) rc=sqlite3_step(row);
    if(rc==SQLITE_DONE) {
        if(alive) sqlite3_result_int(ctx,0);
        else sqlite3_result_null(ctx);
        rc=SQLITE_OK;
        goto done;
    }
    if(rc!=SQLITE_ROW) goto done;
    int stored_type=sqlite3_column_type(row,0);
    if(stored_type!=SQLITE_INTEGER && stored_type!=SQLITE_TEXT && stored_type!=SQLITE_BLOB) {
        rc=SQLITE_MISMATCH;
        goto done;
    }
    /* Older prototype metadata had INTEGER affinity. A text/blob key
       cannot safely be looked up in that schema. */
    if(stored_type!=SQLITE_INTEGER) {
        rc=sqlite3_prepare_v2(db,
            "SELECT type FROM pragma_table_info('_ttl_entries','main') WHERE name='row_id'",
            -1,&type,NULL);
        if(rc==SQLITE_OK) rc=sqlite3_step(type);
        if(rc==SQLITE_ROW) {
            const char *declared=(const char *)sqlite3_column_text(type,0);
            rc=declared && !sqlite3_stricmp(declared,"BLOB") ? SQLITE_OK : SQLITE_MISMATCH;
        } else if(rc==SQLITE_DONE) rc=SQLITE_SCHEMA;
        if(rc!=SQLITE_OK) goto done;
    }

    rc=sqlite3_prepare_v2(db,
        "SELECT expires_at FROM main._ttl_entries WHERE table_name=?1 AND row_id IS ?2 COLLATE BINARY",
        -1,&deadline,NULL);
    if(rc==SQLITE_OK) rc=sqlite3_bind_text(deadline,1,table,-1,SQLITE_TRANSIENT);
    if(rc==SQLITE_OK) rc=sqlite3_bind_value(deadline,2,sqlite3_column_value(row,0));
    if(rc==SQLITE_OK) rc=sqlite3_step(deadline);
    if(rc==SQLITE_DONE) {
        if(alive) sqlite3_result_int(ctx,1);
        else sqlite3_result_null(ctx);
        rc=SQLITE_OK;
    } else if(rc==SQLITE_ROW) {
        if(sqlite3_column_type(deadline,0)!=SQLITE_INTEGER) rc=SQLITE_MISMATCH;
        else {
            sqlite3_int64 expires_at=sqlite3_column_int64(deadline,0);
            if(alive) sqlite3_result_int(ctx,expires_at>now());
            else sqlite3_result_int64(ctx,expires_at);
            rc=SQLITE_OK;
        }
    }
done:
    sqlite3_finalize(deadline);
    sqlite3_finalize(type);
    sqlite3_finalize(row);
    sqlite3_finalize(registration);
    if(rc!=SQLITE_OK) error(ctx,rc,"TTL lookup failed: check registration, key type and metadata schema");
}

static void is_alive(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    (void)argc;
    read_ttl(ctx,v,1);
}

static void expires_at(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    (void)argc;
    read_ttl(ctx,v,0);
}

static void status(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    (void)argc;(void)v;
    Context *c=sqlite3_user_data(ctx);
    Worker *w=c->worker;
    if(!w) {sqlite3_result_text(ctx,"not running",-1,SQLITE_STATIC);return;}
    ttl_mutex_lock(&w->lock);
    sqlite3_int64 last=w->last_check;
    int last_rc=w->last_rc;
    unsigned long failures=w->failures;
    ttl_mutex_unlock(&w->lock);
    sqlite3_stmt *stmt=NULL;
    int rc=sqlite3_prepare_v2(c->db,"SELECT min(expires_at) FROM main._ttl_entries",-1,&stmt,NULL);
    if(rc==SQLITE_OK) rc=sqlite3_step(stmt);
    char *s=NULL;
    if(rc==SQLITE_ROW) {
        if(sqlite3_column_type(stmt,0)==SQLITE_NULL)
            s=sqlite3_mprintf("worker=running last_check=%lld last_rc=%d next_expiry=none overdue_seconds=0 consecutive_errors=%lu",(long long)last,last_rc,failures);
        else {
            sqlite3_int64 earliest=sqlite3_column_int64(stmt,0), t=now();
            sqlite3_int64 overdue=earliest<t ? (earliest<0 && t>INT64_MAX+earliest ? INT64_MAX : t-earliest) : 0;
            s=sqlite3_mprintf("worker=running last_check=%lld last_rc=%d next_expiry=%lld overdue_seconds=%lld consecutive_errors=%lu",(long long)last,last_rc,(long long)earliest,(long long)overdue,failures);
        }
    } else s=sqlite3_mprintf("worker=running last_check=%lld last_rc=%d metadata_rc=%d consecutive_errors=%lu",(long long)last,last_rc,rc,failures);
    sqlite3_finalize(stmt);
    if(s) sqlite3_result_text(ctx,s,-1,sqlite3_free);
    else sqlite3_result_error_nomem(ctx);
}

static void config(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    Context *c=sqlite3_user_data(ctx);
    const char *name=(const char *)sqlite3_value_text(v[0]);
    int fallback=0,min=1,max=0;
    if(name && !strcmp(name,"poll_interval_ms")){fallback=POLL_MS;min=10;max=60000;}
    else if(name && !strcmp(name,"batch_size")){fallback=BATCH;max=10000;}
    else if(name && !strcmp(name,"max_lag_seconds")){fallback=60;max=86400;}
    else if(name && !strcmp(name,"audit")){fallback=0;min=0;max=1;}
    else if(name && !strcmp(name,"audit_retention_seconds")){fallback=AUDIT_RETENTION;min=0;max=INT_MAX;}
    else {error(ctx,SQLITE_MISUSE,"unknown TTL configuration setting");return;}
    if(argc==1){sqlite3_result_int(ctx,config_value(c->db,name,fallback));return;}
    sqlite3_int64 val=sqlite3_value_int64(v[1]);
    if(sqlite3_value_type(v[1])!=SQLITE_INTEGER || val<min || val>max){
        error(ctx,SQLITE_RANGE,"TTL configuration value out of range");return;
    }
    int exists=has_registry(c->db);
    if(exists<=0){error(ctx,SQLITE_MISUSE,"enable TTL on a table before configuring maintenance");return;}
    int rc=exec(c->db,"SAVEPOINT ttl_config");
    if(rc!=SQLITE_OK){error(ctx,rc,"could not begin TTL configuration");return;}
    rc=exec(c->db,"CREATE TABLE IF NOT EXISTS main._ttl_config(name TEXT PRIMARY KEY,value INTEGER NOT NULL)");
    if(rc==SQLITE_OK && !strcmp(name,"audit") && val==1) rc=exec(c->db,AUDIT_SCHEMA);
    sqlite3_stmt *s=NULL;
    if(rc==SQLITE_OK) rc=sqlite3_prepare_v2(c->db,
        "INSERT INTO main._ttl_config VALUES(?1,?2) ON CONFLICT(name) DO UPDATE SET value=excluded.value",-1,&s,NULL);
    if(rc==SQLITE_OK){sqlite3_bind_text(s,1,name,-1,SQLITE_TRANSIENT);sqlite3_bind_int64(s,2,val);rc=sqlite3_step(s);}
    sqlite3_finalize(s);
    if(rc==SQLITE_DONE) rc=exec(c->db,"RELEASE ttl_config");
    if(rc==SQLITE_OK){
        if(c->worker){ttl_mutex_lock(&c->worker->lock);ttl_cond_signal(&c->worker->wake);ttl_mutex_unlock(&c->worker->lock);}
        sqlite3_result_int64(ctx,val);
    } else {exec(c->db,"ROLLBACK TO ttl_config; RELEASE ttl_config");error(ctx,rc,"could not persist TTL configuration");}
}

static void auto_register(sqlite3_context *ctx,int argc,sqlite3_value **v) {
    (void)argc;(void)v;
    int rc=sqlite3_auto_extension((void(*)(void))initialize);
    if(rc==SQLITE_OK) sqlite3_result_int(ctx,1);
    else error(ctx,rc,"could not register TTL for future connections");
}

static int initialize(sqlite3 *db,char **err,const sqlite3_api_routines *api) {
    if(internal_connection) return SQLITE_OK;
    if(!ttl_process_ok()) {
        if(err) *err=api->mprintf("sqlite3ttl: forked process must exec or use spawn before opening SQLite connections");
        return SQLITE_MISUSE;
    }
    ttl_mutex_lock(&registry_lock);
    if (sqlite3_api && sqlite3_api != api) {
        ttl_mutex_unlock(&registry_lock);
        return SQLITE_MISUSE;
    }
    if (!sqlite3_api) { SQLITE_EXTENSION_INIT2(api); }
    ttl_mutex_unlock(&registry_lock);
    (void)err;
    Context *c=calloc(1,sizeof(*c)); if(!c) return SQLITE_NOMEM;
    c->db=db;c->refs=1;
    const struct {const char *name; int n; void (*fn)(sqlite3_context*,int,sqlite3_value**);} funcs[]={
      {"ttl_enable",1,enable},{"ttl_set",3,set_ttl},{"ttl_clear",2,set_ttl},{"ttl_is_alive",2,is_alive},{"ttl_expires_at",2,expires_at},{"ttl_status",0,status},
      {"ttl_validate",0,validate_all},{"ttl_accept_schema",1,accept_schema},{"ttl_auto_register",0,auto_register},{"ttl_config",1,config},{"ttl_config",2,config}
    };
    int rc=SQLITE_OK;
    size_t registered=0;
    for(size_t i=0;i<sizeof(funcs)/sizeof(funcs[0]);i++){
        c->refs++;
        rc=sqlite3_create_function_v2(db,funcs[i].name,funcs[i].n,SQLITE_UTF8|SQLITE_DIRECTONLY,c,funcs[i].fn,NULL,NULL,release);
        if(rc!=SQLITE_OK) break;
        registered++;
    }
    if(rc==SQLITE_OK) {
        int exists=has_registry(db);
        if(exists<0) rc=-exists;
        else if(exists && sqlite3_db_readonly(db,"main")==0) rc=start(c);
    }
    if(rc!=SQLITE_OK) {
        for(size_t i=0;i<registered;i++)
            sqlite3_create_function_v2(db,funcs[i].name,funcs[i].n,SQLITE_UTF8,NULL,NULL,NULL,NULL,NULL);
    }
    release(c);
    return rc;
}

/* Keep code resident because the application can opt into process-wide
   auto-registration. Workers themselves still stop at last close. */
#ifdef _WIN32
__declspec(dllexport)
#endif
int sqlite3_sqlitettl_init(sqlite3 *db,char **err,const sqlite3_api_routines *api) {
    int rc=initialize(db,err,api);
    return rc==SQLITE_OK ? SQLITE_OK_LOAD_PERMANENTLY : rc;
}
