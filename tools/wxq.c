#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sqlite3.h>
int sqlite3_key(sqlite3*, const void*, int);
static int hexval(char c){if(c>='0'&&c<='9')return c-'0';if(c>='a'&&c<='f')return c-'a'+10;if(c>='A'&&c<='F')return c-'A'+10;return -1;}
static int hex2bin(const char*h,unsigned char*o,int n){for(int i=0;i<n;i++){int hi=hexval(h[2*i]),lo=hexval(h[2*i+1]);if(hi<0||lo<0)return -1;o[i]=(unsigned char)((hi<<4)|lo);}return 0;}
static int load_key(const char*arg,unsigned char*out,int*out_len){
    char line[256];
    const char *src=arg;
    int clear_line=0;
    if(strcmp(arg,"@stdin")==0){
        if(!fgets(line,sizeof line,stdin))return -1;
        size_t l=strlen(line);
        while(l>0&&(line[l-1]=='\n'||line[l-1]=='\r'))line[--l]='\0';
        src=line;
        clear_line=1;
    } else if(strcmp(arg,"@env")==0||strcmp(arg,"-")==0){
        src=getenv("WXR_DB_KEY");
    }
    int rc=-1;
    if(src){
        size_t len=strlen(src);
        if(len>=2&&len<=64&&(len%2)==0){
            int kl=(int)(len/2);
            if(hex2bin(src,out,kl)==0){*out_len=kl;rc=0;}
        }
    }
    if(clear_line)memset(line,0,sizeof line);
    return rc;
}
static void esc(const unsigned char*s,int n){ if(!s){printf("\\N");return;} for(int i=0;i<n;i++){unsigned char c=s[i]; if(c=='\t')printf("\\t"); else if(c=='\n')printf("\\n"); else if(c=='\r')printf("\\r"); else if(c=='\\')printf("\\\\"); else putchar(c);} }
int main(int argc,char**argv){
    if(argc<4){fprintf(stderr,"usage: %s db <keyhex|@stdin|@env> sql\n",argv[0]);return 1;}
    unsigned char key[32]; int kl=0; if(load_key(argv[2],key,&kl)!=0){fprintf(stderr,"bad key\n");return 2;}
    /* 只读打开：库文件连写权限都不申请，任何写语句都会失败 */
    const char *q=argv[3]; while(*q==' '||*q=='\n'||*q=='\t')q++;
    if(strncasecmp(q,"select",6)!=0){fprintf(stderr,"readonly: only SELECT is allowed\n");memset(key,0,sizeof key);return 6;}
    sqlite3 *db=NULL; if(sqlite3_open_v2(argv[1],&db,SQLITE_OPEN_READONLY,NULL)!=SQLITE_OK){fprintf(stderr,"open: %s\n",db?sqlite3_errmsg(db):"oom");if(db)sqlite3_close(db);memset(key,0,sizeof key);return 3;}
    sqlite3_key(db,key,kl);
    memset(key,0,sizeof key);
    sqlite3_stmt *st=NULL; int rc=sqlite3_prepare_v2(db,argv[3],-1,&st,NULL);
    if(rc!=SQLITE_OK){fprintf(stderr,"prepare rc=%d %s\n",rc,sqlite3_errmsg(db));sqlite3_close(db);return 4;}
    while((rc=sqlite3_step(st))==SQLITE_ROW){
        int n=sqlite3_column_count(st);
        for(int i=0;i<n;i++){ if(i)putchar('\t');
            if(sqlite3_column_type(st,i)==SQLITE_BLOB){ const unsigned char*b=sqlite3_column_blob(st,i); int len=sqlite3_column_bytes(st,i); printf("0x"); for(int j=0;j<len;j++)printf("%02x",b[j]); }
            else { const unsigned char*t=sqlite3_column_text(st,i); esc(t, sqlite3_column_bytes(st,i)); } }
        putchar('\n');
    }
    int exit_rc=0;
    if(rc!=SQLITE_DONE){fprintf(stderr,"step rc=%d %s\n",rc,sqlite3_errmsg(db));exit_rc=5;}
    sqlite3_finalize(st); sqlite3_close(db); return exit_rc;
}
