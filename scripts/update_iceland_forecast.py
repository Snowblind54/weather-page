"""ECMWF IFS open-data Europe and Arctic maps, with native three-hour periods.

Only selected GRIB messages are fetched by range. Hourly instantaneous fields
are interpolated numerically, not by blending coloured images. Precipitation
is a three-hour mean rate; gusts retain the maximum over their native GRIB interval.
"""
import base64
import gzip
import io
import http.client
import json
import math
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import eccodes as ec
import numpy as np
from PIL import Image
from scipy.interpolate import RegularGridInterpolator
import ecmwf_open_grid as tiers
import forecast_wind_vectors as wind_vectors
from forecast_precipitation import ecmwf_phase,paint_phase

ROOT = 'https://data.ecmwf.int/forecasts/'
BOUNDS = [-30, 18, 60, 84]
ASSET_VERSION = 'euroatlantic-v5'
POINT_BOUNDS = [-28, 61, -12, 69]
EUROPE_GUST_AREAS = [[west,south,west+30,south+22] for south in (18,40,62) for west in (-30,0,30)]
GUST_FILE = 'gust-grid-v1.json'
SIZE = 2048
PARAMS = {'2t', '10u', '10v', 'tp', 'tcc', '10fg', 'ptype'}
FIELDS = {'temperature':'air_temperature_2m', 'rain':'precipitation_amount',
          'wind':'wind_speed_10m', 'gusts':'wind_speed_of_gust', 'clouds':'cloud_area_fraction'}
RANGES = {'temperature':(213.15,333.15), 'rain':(.1,10), 'wind':(0,30),
          'gusts':(0,40), 'clouds':(0,1)}
USER_AGENT = 'NorthernWeather/1.0 https://github.com/Snowblind54/weather-page'

def iso(t):
    return t.isoformat(timespec='milliseconds').replace('+00:00','Z')

def asset_version(resolution):
    return ASSET_VERSION if resolution==.1 else 'euroatlantic-v4'

def url(run, step, suffix, resolution=.1):
    return tiers.url(ROOT,run,step,suffix,resolution)


def request(address, start=None, length=None):
    headers = {'User-Agent':USER_AGENT}
    if start is not None: headers['Range'] = f'bytes={start}-{start+length-1}'
    for attempt in range(4):
        # The shared decoder is used by both regional updaters. Space requests
        # and honour provider slow-down replies instead of restarting a cycle.
        time.sleep(2)
        try:
            with urllib.request.urlopen(urllib.request.Request(address,headers=headers),timeout=90) as response:
                if start is not None:
                    if response.status != 206 or not response.headers.get('Content-Range','').startswith(f'bytes {start}-'):
                        raise ValueError('ECMWF server did not honour byte range')
                data = response.read((length if length is not None else 4*1024*1024)+1)
                if start is not None and len(data) < length:
                    raise http.client.IncompleteRead(data, length-len(data))
                if start is not None and len(data) > length: raise ValueError('Oversized GRIB message')
                return data
        except urllib.error.HTTPError as error:
            if error.code not in (429, 502, 503, 504) or attempt == 3: raise
            try: retry_after = float(error.headers.get('Retry-After', 0))
            except (TypeError, ValueError): retry_after = 0
            delay = max(15*2**attempt, retry_after)
            if delay > 120: raise
            print('ECMWF transient HTTP error',error.code,'waiting',delay,'seconds',flush=True)
        except (ConnectionError, TimeoutError, http.client.IncompleteRead, urllib.error.URLError) as error:
            # RemoteDisconnected is a ConnectionResetError. urllib may also
            # wrap the same socket error when opening the connection.
            cause = error.reason if isinstance(error, urllib.error.URLError) else error
            if attempt == 3 or not isinstance(cause, (ConnectionError, TimeoutError, http.client.IncompleteRead)):
                raise
            delay = 5 * 2**attempt
            print(f'ECMWF {type(cause).__name__}; retry {attempt+1}/3 in {delay}s',flush=True)
        time.sleep(delay)

def index(run, step, resolution=.1):
    return tiers.index(ROOT,run,step,request,PARAMS,resolution)


def decode(raw, run, step, bounds=None):
    bounds = BOUNDS if bounds is None else bounds
    g = ec.codes_new_from_message(raw)
    try:
        valid = datetime.strptime(str(ec.codes_get(g,'validityDate'))+f"{ec.codes_get(g,'validityTime'):04d}",'%Y%m%d%H%M').replace(tzinfo=timezone.utc)
        reference = datetime.strptime(str(ec.codes_get(g,'dataDate'))+f"{ec.codes_get(g,'dataTime'):04d}",'%Y%m%d%H%M').replace(tzinfo=timezone.utc)
        if reference != run or valid != run+timedelta(hours=step): raise ValueError('ECMWF run/time mismatch')
        lats = np.round(ec.codes_get_array(g,'latitudes'),8)
        lons = np.round((ec.codes_get_array(g,'longitudes')+180)%360-180,8)
        if bounds[0]<-180:
            # One continuous grid across Alaska's date-line islands.
            lons = np.where(lons>bounds[2],lons-360,lons)
        values = ec.codes_get_values(g)
        mask = (lats>=bounds[1]-.25)&(lats<=bounds[3]+.25)&(lons>=bounds[0]-.25)&(lons<=bounds[2]+.25)
        lat, lon = np.unique(lats[mask]), np.unique(lons[mask])
        grid = np.full((len(lat),len(lon)),np.nan)
        grid[np.searchsorted(lat,lats[mask]),np.searchsorted(lon,lons[mask])] = values[mask]
        if not np.isfinite(grid).all(): raise ValueError('Incomplete Iceland grid')
        return lat,lon,grid,ec.codes_get(g,'units'),int(ec.codes_get(g,'startStep')),int(ec.codes_get(g,'endStep')),float(ec.codes_get(g,'packingError'))
    finally: ec.codes_release(g)

def read_step(run, step, rows=None, bounds=None):
    result = {}
    for name, row in (rows or index(run,step)).items():
        if step==0 and name in {'10fg','ptype'}: continue
        offset,length = int(row['_offset']),int(row['_length'])
        if not 0 < length < 32*1024*1024: raise ValueError('Unexpected GRIB size')
        raw = request(row.get('_grib_url') or url(run,step,'grib2'),offset,length)
        lat,lon,grid,unit,start,end,packing_error = decode(raw,run,step,bounds)
        spacing=row.get('_grid_spacing',.25)
        if spacing not in (.1,.25) or any(not np.allclose(np.diff(axis),spacing,atol=1e-6) for axis in (lat,lon)):
            raise ValueError('ECMWF grid spacing does not match selected tier')
        result['grid_spacing_degrees']=spacing
        expected = {'2t':{'K'},'10u':{'m s**-1'},'10v':{'m s**-1'},'tp':{'m'},
                    'tcc':{'(0 - 1)','1'},'10fg':{'m s**-1'},'ptype':{'(Code table 4.201)','Code table 4.201','1'}}[name]
        if unit not in expected: raise ValueError(f'Unexpected {name} units: {unit}')
        if name=='tp' and (start!=0 or end!=step): raise ValueError('Rain is not accumulation since run start')
        if name=='tp':
            # Surface TP uses 12-bit CCSDS packing. Later global totals
            # need a larger quantum; retain that measured bound for deaccumulation.
            maximum_error=.0005
            if not math.isfinite(packing_error) or not 0<=packing_error<=maximum_error:
                raise ValueError('Unexpected precipitation packing error')
            result['tp_packing_error']=packing_error
        if name=='10fg':
            if end!=step or not 0<=start<end: raise ValueError('Invalid native gust interval')
            result['gust_start']=start
            result['gust_end']=end
        limits = {'2t':(180,340),'10u':(-150,150),'10v':(-150,150),'tp':(-1e-7,5),
                  'tcc':(-1e-6,1.000001),'10fg':(0,150),'ptype':(0,255)}[name]
        if name=='ptype' and not np.equal(grid,np.round(grid)).all():raise ValueError('Noncategorical precipitation type')
        if grid.min()<limits[0] or grid.max()>limits[1]: raise ValueError(f'Invalid {name} values')
        if 'lat' in result and (not np.array_equal(lat,result['lat']) or not np.array_equal(lon,result['lon'])):
            raise ValueError('ECMWF surface grids differ')
        result.update(lat=lat,lon=lon)
        result[name] = grid
    return result

def hourly_fields(lower, upper, fraction):
    mix = lambda name: lower[name]*(1-fraction)+upper[name]*fraction
    delta = upper['tp']-lower['tp']
    # CCSDS may truncate to a full quantum; ecCodes packingError is half a
    # quantum. Independently packed totals can therefore differ by the sum
    # of their full quanta even when physical accumulation did not decrease.
    tolerance=2*(lower.get('tp_packing_error',0)+upper.get('tp_packing_error',0))+1e-10
    if delta.min() < -tolerance: raise ValueError('Precipitation accumulation decreased beyond GRIB packing error')
    return {'temperature':mix('2t'), 'wind':np.hypot(mix('10u'),mix('10v')),
            'clouds':np.clip(mix('tcc'),0,1), 'rain':np.maximum(0,delta)*1000/3,
            'gusts':upper['10fg']}

def gust_grid(frames, run, bounds=None, region=None):
    """Compact native grid for Iceland point readings; retain native maxima."""
    bounds = POINT_BOUNDS if bounds is None else bounds
    first=frames[min(frames)]
    latmask=(first['lat']>=bounds[1])&(first['lat']<=bounds[3])
    lonmask=(first['lon']>=bounds[0])&(first['lon']<=bounds[2])
    lats=first['lat'][latmask];lons=first['lon'][lonmask]
    if len(lats)<2 or len(lons)<2:raise ValueError('Incomplete Iceland gust grid')
    samples=[]
    for step,frame in sorted(frames.items()):
        if step==0:continue
        if not np.array_equal(frame['lat'],first['lat']) or not np.array_equal(frame['lon'],first['lon']):
            raise ValueError('Gust grids differ')
        values=frame['10fg'][np.ix_(latmask,lonmask)]
        if not np.isfinite(values).all() or values.min()<0 or values.max()>150:raise ValueError('Invalid point gust values')
        samples.append({'time':iso(run+timedelta(hours=step)),
                        'start':iso(run+timedelta(hours=frame['gust_start'])),
                        'end':iso(run+timedelta(hours=frame['gust_end'])),
                        'values':gust_values(values,first.get('grid_spacing_degrees',.25))})
    return {'source':'ECMWF IFS open data','reference_time':run.isoformat(),'units':'m/s',
            **({'region':region} if region else {}), 'bounds':bounds,'grid_spacing_degrees':first.get('grid_spacing_degrees',.25),**gust_encoding(first.get('grid_spacing_degrees',.25)),'latitudes':lats.tolist(),
            'longitudes':lons.tolist(),'samples':samples,
            'processing':'Nearest native grid point and forecast within 90 minutes. Maxima retain their native interval; no temporal interpolation. Fine-grid speeds are rounded to 0.01 m/s.'}

def write_gust_grid(frames, run, destination):
    destination.write_text(json.dumps(gust_grid(frames,run),separators=(',',':'))+'\n')

def gust_manifest(cycle):
    return {'path':f'data/forecast-iceland-cache/{cycle}/{GUST_FILE}',
            'bounds':POINT_BOUNDS,'units':'m/s','sampling':'nearest native grid point and forecast'}

def europe_gust_manifest(cycle):
    return [{'path':f'data/forecast-iceland-cache/{cycle}/europe-gust-grid-{i}-v1.json',
             'bounds':bounds,'units':'m/s'} for i,bounds in enumerate(EUROPE_GUST_AREAS)]

def write_europe_gusts(frames, run, destination):
    for i,bounds in enumerate(EUROPE_GUST_AREAS):
        target=destination/f'europe-gust-grid-{i}-v1.json'
        temporary=target.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(gust_grid(frames,run,bounds,'Europe'),separators=(',',':'))+'\n')
        temporary.replace(target)

def nordic_exclusion(alpha, bounds):
    """Reproject the Nordic domain alpha, including dry precipitation areas."""
    merc = lambda v: math.log(math.tan(math.pi/4+math.radians(v)/2))
    x=np.linspace(BOUNDS[0],BOUNDS[2],SIZE)
    y=np.linspace(merc(BOUNDS[3]),merc(BOUNDS[1]),SIZE)
    west,south,east,north=bounds
    inside_x=(x>=west)&(x<=east)
    inside_y=(y>=merc(south))&(y<=merc(north))
    cols=np.clip(np.rint((x-west)/(east-west)*(alpha.shape[1]-1)),0,alpha.shape[1]-1).astype(int)
    rows=np.clip(np.rint((merc(north)-y)/(merc(north)-merc(south))*(alpha.shape[0]-1)),0,alpha.shape[0]-1).astype(int)
    coverage=alpha[np.ix_(rows,cols)]>0
    return coverage & inside_y[:,None] & inside_x[None,:]

def nordic_exclusion_for_time(nordic, key, exclusion):
    # Beyond the Nordic forecast horizon ECMWF must fill its former footprint.
    return exclusion if key in nordic.get('images', {}).get('temperature', {}) else None

def render(grid, lat, lon, kind, palette, destination, exclusion=None, bounds=None, size=None, precipitation_type=None):
    bounds = BOUNDS if bounds is None else bounds
    size = SIZE if size is None else size
    # Equal spacing in Mercator y is essential for Leaflet imageOverlay.
    merc = lambda v: math.log(math.tan(math.pi/4+math.radians(v)/2))
    y = np.linspace(merc(bounds[3]),merc(bounds[1]),size)
    sample_lat = np.clip(np.degrees(2*np.arctan(np.exp(y))-math.pi/2),bounds[1],bounds[3])
    sample_lon = np.linspace(bounds[0],bounds[2],size)
    lo,hi = RANGES[kind]
    sampler = RegularGridInterpolator((lat,lon),grid,bounds_error=True)
    pixels = np.empty((size,size,4),dtype=np.uint8)
    phases=np.zeros((size,size),dtype=np.uint8) if kind=='rain' and precipitation_type is not None else None
    phase_sampler=RegularGridInterpolator((lat,lon),precipitation_type,method='nearest',bounds_error=True) if phases is not None else None
    # Small row blocks avoid a large 2048² coordinate array on the runner.
    for first in range(0,size,64):
        la,ln = np.meshgrid(sample_lat[first:first+64],sample_lon,indexing='ij')
        values = sampler(np.stack((la,ln),axis=-1))
        bins = np.clip(np.floor((values-lo)/(hi-lo)*len(palette)+1e-9),0,len(palette)-1).astype(int)
        rgba = palette[bins].copy()
        if kind=='rain': rgba[values<lo,3]=0
        if exclusion is not None: rgba[exclusion[first:first+64],3]=0
        pixels[first:first+64] = rgba
        if phase_sampler is not None:phases[first:first+64]=ecmwf_phase(phase_sampler(np.stack((la,ln),axis=-1)))
    image=Image.fromarray(pixels)
    if phases is not None:image=paint_phase(image,phases)
    image.save(destination,format='WEBP',lossless=True,method=4)

def ensure_nordic_inputs(nordic, root, restore=None):
    """Hydrate just the domain mask and palettes referenced by this manifest.

    Nordic images live in R2 (or the GitHub fallback), not the source checkout.
    Resolve dependencies before downloading a full ECMWF run.
    """
    paths = [next(iter(nordic['images']['temperature'].values())),
             *(nordic['legends'][kind] for kind in FIELDS)]
    for path in paths:
        if not (root / path).resolve().is_relative_to((root / 'data/forecast-cache').resolve()):
            raise ValueError('Nordic rendering input escapes forecast cache')
    if any(not (root / path).is_file() for path in paths):
        if restore is None:
            from hydrate_r2_data import restore_inputs
            restore = restore_inputs
        restore(paths)
    for path in paths:
        with Image.open(root / path) as image:
            image.verify()
    return root / paths[0]

def gust_encoding(resolution):
    return {'encoding':'uint16-le-gzip-base64','scale':.01} if resolution==.1 else {}

def gust_values(values,resolution):
    if resolution==.1:
        return base64.b64encode(gzip.compress(np.rint(values*100).astype('<u2').tobytes(),mtime=0)).decode('ascii')
    return np.round(values,3).ravel().tolist()

def main():
    data = Path(__file__).resolve().parents[1]/'data'
    nordic = json.loads((data/'forecast-map.json').read_text())
    previous_path = data/'forecast-iceland.json'
    previous = json.loads(previous_path.read_text()) if previous_path.exists() else {}
    coverage_path = ensure_nordic_inputs(nordic, data.parent)
    now = datetime.now(timezone.utc)
    def cached(trial,resolution):
        if previous.get('reference_time')!=trial.isoformat() or previous.get('asset_version')!=asset_version(resolution) or previous.get('bounds')!=BOUNDS:return False
        cycle=trial.strftime('%Y%m%dT%HZ')+'-'+asset_version(resolution)
        paths=[p for frames in previous.get('images',{}).values() for p in frames.values()]
        info=gust_manifest(cycle);europe=europe_gust_manifest(cycle)
        vectors=previous.get('wind_vectors',{}).get('frames',{})
        return previous.get('wind_vectors',{}).get('version')==1 and len(vectors)==87 and len(paths)==435 and previous.get('gust_grid')==info and previous.get('europe_gust_grids')==europe and all((data.parent/p).is_file() for p in paths+[info['path']]+[g['path'] for g in europe]+list(vectors.values()))
    run,resolution,first,last=tiers.choose_cycle(now,index,cached)
    if first is None:
        print('Europe and Arctic IFS tier already current:',resolution,run,flush=True);return
    frames = {}
    for step in range(0,91,3):
        frames[step] = read_step(run,step,first if step==0 else last if step==90 else index(run,step,resolution))
        print('Downloaded Iceland fields:',step,'/ 90 hours',flush=True)
    root = data/'forecast-iceland-cache';root.mkdir(exist_ok=True)
    cycle = run.strftime('%Y%m%dT%HZ')+'-'+asset_version(resolution)
    stage = Path(tempfile.mkdtemp(prefix='_staging-',dir=root))
    try:
        write_gust_grid(frames,run,stage/GUST_FILE)
        write_europe_gusts(frames,run,stage)
        # Temperature alpha describes the model domain. Rain alpha also marks
        # dry pixels, so it cannot be used to decide which model has priority.
        with Image.open(coverage_path) as im:
            exclusion=nordic_exclusion(np.array(im.convert('RGBA'))[:,:,3],nordic['bounds'])
        palettes = {}
        for kind in FIELDS:
            legend = data.parent/nordic['legends'][kind]
            with Image.open(legend) as im:
                rgba = np.array(im.convert('RGBA'))
                palettes[kind] = rgba[rgba.shape[0]//2,np.linspace(2,253,128 if kind=='temperature' else 64).round().astype(int)]
            shutil.copyfile(legend,stage/(kind+'-legend.webp'))
        images = {kind:{} for kind in FIELDS};periods = {};times = []
        for hour in range(3,90):
            valid = run+timedelta(hours=hour);lower=hour//3*3;upper=lower+3
            fields = hourly_fields(frames[lower],frames[upper],(hour-lower)/3)
            gust_step=int(round(hour/3))*3
            fields['gusts']=frames[gust_step]['10fg']
            key = iso(valid);times.append(key)
            wind_vectors.write_ecmwf(frames[lower],frames[upper],(hour-lower)/3,BOUNDS,key,stage/wind_vectors.filename(key))
            periods[key] = {'start':iso(run+timedelta(hours=lower)), 'end':iso(run+timedelta(hours=upper)),
                            'interpolated':hour%3!=0,
                            'precipitation_type_time':iso(run+timedelta(hours=lower)),
                            'gust_start':iso(run+timedelta(hours=frames[gust_step]['gust_start'])),
                            'gust_end':iso(run+timedelta(hours=frames[gust_step]['gust_end'])),
                            'gust_sample_time':iso(run+timedelta(hours=gust_step))}
            for kind,grid in fields.items():
                filename = kind+'-'+valid.strftime('%Y%m%dT%HZ')+'.webp'
                render(grid,frames[lower]['lat'],frames[lower]['lon'],kind,palettes[kind],stage/filename,
                       nordic_exclusion_for_time(nordic,key,exclusion),precipitation_type=frames[lower].get('ptype') if kind=='rain' else None)
                images[kind][key] = f'data/forecast-iceland-cache/{cycle}/{filename}'
            if hour%6==0: print('Rendered hourly Iceland maps:',hour,'/ 90',flush=True)
        size = sum(p.stat().st_size for p in stage.iterdir())
        if size>200*1024*1024: raise ValueError('Europe and Arctic cache exceeds 200 MiB')
        target=root/cycle
        if target.exists(): shutil.rmtree(target)
        stage.rename(target)
        manifest = {'delivery':'static-regional-images','asset_root':'forecast-iceland-cache',
                    'asset_version':asset_version(resolution),'temperature_range_celsius':[-60,60],'source':'ECMWF IFS open data · Europe, Iceland and Arctic','reference_time':run.isoformat(),
                    'generated_at':datetime.now(timezone.utc).isoformat(),'bounds':BOUNDS,'layers':FIELDS,
                    'wind_vectors':wind_vectors.descriptor('forecast-iceland-cache',cycle,times),
                    'images':images,'cached_times':times,'periods':periods,'image_size':[SIZE,SIZE],
                    'legends':{k:f'data/forecast-iceland-cache/{cycle}/{k}-legend.webp' for k in FIELDS},
                    'grid_spacing_degrees':resolution,'resolution_label':'9 km · 0.1°' if resolution==.1 else '0.25° fallback','native_step_hours':3,'cache_bytes':size,'licence':'CC BY 4.0',
                    'documentation':'https://www.ecmwf.int/en/forecasts/datasets/open-data',
                    'source_variables':sorted(PARAMS),
                    'precipitation_types':{'version':1,'source':'ECMWF IFS precipitation type','method':'Nearest-neighbour categories, held from the preceding native three-hour valid time; no categorical interpolation. Intensity is the three-hour mean liquid-water-equivalent rate.'},
                    'gust_grid':gust_manifest(cycle),'europe_gust_grids':europe_gust_manifest(cycle),
                    'nordic_priority':{'bounds':nordic['bounds'],'coverage_source':str(coverage_path.relative_to(data.parent)),
                                       'method':'Nordic temperature-domain alpha excludes ECMWF under every layer, including dry rain pixels.'},
                    'processing':'Hourly temperature, wind components and cloud cover are linearly interpolated. Rain is a native three-hour mean rate; gusts use the nearest native forecast and retain its maximum interval.'}
        temp=data/'forecast-iceland.json.tmp';temp.write_text(json.dumps(manifest,indent=2)+'\n');temp.replace(previous_path)
        # Mirror only the complete current cycle; retired R2 assets expire centrally.
        cycles=[p for p in root.iterdir() if p.is_dir() and re.fullmatch(r'\d{8}T\d{2}Z(?:-(?:atlantic-v1|euroatlantic-v2|euroatlantic-v3|euroatlantic-v4|euroatlantic-v5))?',p.name)]
        for old in cycles:
            if old!=target: shutil.rmtree(old)
        print('Published Europe and Arctic:',len(times),'hours;',round(size/1024/1024,2),'MiB',flush=True)
    finally:
        if stage.exists(): shutil.rmtree(stage)

if __name__=='__main__': main()






