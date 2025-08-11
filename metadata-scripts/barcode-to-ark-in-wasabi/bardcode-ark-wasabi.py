import subprocess
import json
import pandas as pd
import os
 
df=pd.read_csv("mints.csv").sort_values(by=['num'], ascending=True).head(1)
 
base="s3://urbanatlases"
 
for index,row in df.iterrows():
    print(row)
 
    # handle directory stuff
 
    if not os.path.isdir('urbanatlases'):
        os.mkdir("urbanatlases")
    if not os.path.isdir(f"urbanatlases/{row['mint']}"):
        os.mkdir(f"urbanatlases/{row['mint']}")
 
    # only do stuff on the old layers
    # they have barcode values that aren't '999'
 
    if row['bc'] != "999":
 
        # update tileset.json files to match new ID path
 
        if not os.path.isfile(f'urbanatlases/{row['mint']}/tileset.json'):
            subprocess.call(["s3cmd", "get", f"{base}/{row['mint']}/tileset.json", f"urbanatlases/{row['mint']}/tileset.json"])
 
            with open(f"urbanatlases/{row['mint']}/tileset.json", "r") as tileset:
                data=json.load(tileset)
            
            data['tiles']="https://s3.us-east-2.wasabisys.com/urbanatlases/"+row['mint']+"/tiles/{z}/{x}/{y}.png"
            data['data']="https://s3.us-east-2.wasabisys.com/urbanatlases/"+row['mint']+"/plates.geojson"
    
            with open(f"urbanatlases/{row['mint']}/tileset.json", "w") as tileset:
                json.dump(data,tileset)
        
        # copy the plates files from barcode folders to new ID folders
        
        subprocess.call(["s3cmd", "cp", f"{base}/{row['bc']}/src/footprint/Boundary.geojson", f"{base}/{row['mint']}/plates.geojson"])
 
        # copy the tiles files from barcode folders to ID folders
 
        print(f"Moving TILES from barcode {row['bc']} to ARK {row['mint']}")
 
        subprocess.call(["s3cmd", "cp", f"{base}/{row['bc']}/tiles/", f"{base}/{row['mint']}/tiles/", "--recursive"])