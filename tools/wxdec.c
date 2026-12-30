#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sqlite3.h>
int sqlite3_key(sqlite3*, const void*, int);
static int hexval(char c){if(c>='0'&&c<='9')return c-'0';if(c>='a'&&c<='f')return c-'a'+10;if(c>='A'&&c<='F')return c-'A'+10;return -1;}
static int h2b(const char*h,unsigned char*o,int n){for(int i=0;i<n;i++){int hi=hexval(h[2*i]),lo=hexval(h[2*i+1]);if(hi<0||lo<0)return -1;o[i]=(unsigned char)((hi<<4)|lo);}return 0;}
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
      if(h2b(src,out,kl)==0){*out_len=kl;rc=0;}
    }
  }
  if(clear_line)memset(line,0,sizeof line);
  return rc;
}
int main(int c,char**v){
  if(c<4){fprintf(stderr,"usage: %s in.db <keyhex|@stdin|@env> out.db\n",v[0]);return 1;}
  unsigned char k[32]; int kl=0;
  if(load_key(v[2],k,&kl)!=0){fprintf(stderr,"bad key\n");return 2;}
  sqlite3 *db=0;
  if(sqlite3_open(v[1],&db)!=SQLITE_OK){fprintf(stderr,"open: %s\n",db?sqlite3_errmsg(db):"oom");if(db)sqlite3_close(db);return 3;}
  sqlite3_key(db,k,kl);
  memset(k,0,sizeof k);
  char *e=0; int rc;
  rc=sqlite3_exec(db,"SELECT count(*) FROM sqlite_master",0,0,&e);
  printf("key rc=%d ext=%d %s\n",rc,sqlite3_extended_errcode(db),e?e:"ok"); if(e)sqlite3_free(e); e=0;
  if(rc!=SQLITE_OK){sqlite3_close(db);return rc;}
  char *sql=sqlite3_mprintf("ATTACH DATABASE %Q AS p KEY ''",v[3]);
  if(!sql){sqlite3_close(db);return 4;}
  rc=sqlite3_exec(db,sql,0,0,&e);
  sqlite3_free(sql);
  printf("attach rc=%d ext=%d %s\n",rc,sqlite3_extended_errcode(db),e?e:"ok"); if(e)sqlite3_free(e); e=0;
  if(rc==0){ rc=sqlite3_exec(db,"SELECT sqlcipher_export('p')",0,0,&e); printf("export rc=%d %s\n",rc,e?e:"ok"); if(e)sqlite3_free(e); }
  sqlite3_close(db);
  if(rc==0) chmod(v[3], 0600);
  return rc;
}
