#ifndef TTL_PLATFORM_H
#define TTL_PLATFORM_H

/* The worker owns a SQLite connection. The calling connection never uses
 * the worker's mutex or condition variable while doing SQLite I/O. */
#ifdef _WIN32
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0601
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <process.h>
#include <stdint.h>

typedef HANDLE ttl_thread;
typedef SRWLOCK ttl_mutex;
typedef CONDITION_VARIABLE ttl_cond;
#define TTL_MUTEX_INITIALIZER SRWLOCK_INIT
#define TTL_THREAD_LOCAL __declspec(thread)
#define TTL_THREAD_RETURN unsigned
#define TTL_THREAD_CALL __stdcall
#define TTL_THREAD_RESULT 0

static int ttl_mutex_init(ttl_mutex *m) { InitializeSRWLock(m); return 0; }
static void ttl_mutex_destroy(ttl_mutex *m) { (void)m; }
static void ttl_mutex_lock(ttl_mutex *m) { AcquireSRWLockExclusive(m); }
static void ttl_mutex_unlock(ttl_mutex *m) { ReleaseSRWLockExclusive(m); }
static int ttl_cond_init(ttl_cond *c) { InitializeConditionVariable(c); return 0; }
static void ttl_cond_destroy(ttl_cond *c) { (void)c; }
static void ttl_cond_signal(ttl_cond *c) { WakeConditionVariable(c); }
static void ttl_cond_wait_ms(ttl_cond *c, ttl_mutex *m, int ms) {
    (void)SleepConditionVariableSRW(c,m,(DWORD)ms,0);
}
static int ttl_thread_create(ttl_thread *t, unsigned (__stdcall *fn)(void *), void *arg) {
    uintptr_t h=_beginthreadex(NULL,0,fn,arg,0,NULL);
    if(!h) return -1;
    *t=(HANDLE)h;
    return 0;
}
static void ttl_thread_join(ttl_thread t) {
    (void)WaitForSingleObject(t,INFINITE);
    CloseHandle(t);
}
/* Windows has no fork, so no inherited worker registry can exist. */
static int ttl_process_ok(void) { return 1; }

#else
#include <pthread.h>
#include <stdatomic.h>
#include <unistd.h>
#include <time.h>

typedef pthread_t ttl_thread;
typedef pthread_mutex_t ttl_mutex;
typedef pthread_cond_t ttl_cond;
#define TTL_MUTEX_INITIALIZER PTHREAD_MUTEX_INITIALIZER
#define TTL_THREAD_LOCAL _Thread_local
#define TTL_THREAD_RETURN void *
#define TTL_THREAD_CALL
#define TTL_THREAD_RESULT NULL

static int ttl_mutex_init(ttl_mutex *m) { return pthread_mutex_init(m,NULL); }
static void ttl_mutex_destroy(ttl_mutex *m) { pthread_mutex_destroy(m); }
static void ttl_mutex_lock(ttl_mutex *m) { pthread_mutex_lock(m); }
static void ttl_mutex_unlock(ttl_mutex *m) { pthread_mutex_unlock(m); }
static int ttl_cond_init(ttl_cond *c) { return pthread_cond_init(c,NULL); }
static void ttl_cond_destroy(ttl_cond *c) { pthread_cond_destroy(c); }
static void ttl_cond_signal(ttl_cond *c) { pthread_cond_signal(c); }
static void ttl_cond_wait_ms(ttl_cond *c, ttl_mutex *m, int ms) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME,&ts);
    ts.tv_sec+=ms/1000;
    ts.tv_nsec+=(ms%1000)*1000000L;
    if(ts.tv_nsec>=1000000000L) { ts.tv_sec++; ts.tv_nsec-=1000000000L; }
    pthread_cond_timedwait(c,m,&ts);
}
static int ttl_thread_create(ttl_thread *t, void *(*fn)(void *), void *arg) {
    return pthread_create(t,NULL,fn,arg);
}
static void ttl_thread_join(ttl_thread t) { pthread_join(t,NULL); }
static int ttl_process_ok(void) {
    static atomic_int owner_pid;
    int pid=(int)getpid(), expected=0;
    atomic_compare_exchange_strong(&owner_pid,&expected,pid);
    return atomic_load(&owner_pid)==pid;
}
#endif
#endif
