import importlib.util
import tempfile
import json
from datetime import datetime,timezone
import unittest
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from unittest.mock import MagicMock, patch
from http.client import RemoteDisconnected, IncompleteRead
from urllib.error import HTTPError, URLError

import numpy as np
from PIL import Image

spec=importlib.util.spec_from_file_location('iceland',Path(__file__).resolve().parents[1]/'scripts/update_iceland_forecast.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

class ForecastDownloadTests(unittest.TestCase):
    url = 'https://example.org/forecast.grib2'

    def response(self, data):
        response = MagicMock(status=206, headers={'Content-Range':'bytes 100-103/200'})
        response.__enter__.return_value = response
        response.read.return_value = data
        return response

    def test_disconnect_and_short_read_retry_only_same_range(self):
        replies = [RemoteDisconnected(), self.response(b'gr'), self.response(b'grib')]
        with patch.object(m.time, 'sleep') as sleep, patch.object(m.urllib.request, 'urlopen', side_effect=replies) as get:
            self.assertEqual(m.request(self.url,100,4), b'grib')
            self.assertEqual([call.args[0].get_header('Range') for call in get.call_args_list], ['bytes=100-103']*3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [2,5,2,10,2])

    def test_persistent_download_failure_stops_after_four_attempts(self):
        for error in (RemoteDisconnected(), URLError(TimeoutError()), IncompleteRead(b'g',3)):
            with self.subTest(error=error), patch.object(m.time,'sleep'), patch.object(m.urllib.request,'urlopen',side_effect=error) as get:
                with self.assertRaises(type(error)):
                    m.request(self.url,100,4)
                self.assertEqual(get.call_count,4)

    def test_rate_limit_delay_and_no_retry_for_missing_file(self):
        replies = [HTTPError(self.url,429,'slow down',{'Retry-After':'40'},None),
                   HTTPError(self.url,404,'missing',{},None)]
        with patch.object(m.time,'sleep') as sleep, patch.object(m.urllib.request,'urlopen',side_effect=replies) as get:
            with self.assertRaises(HTTPError) as caught:
                m.request(self.url)
            self.assertEqual(caught.exception.code,404)
            sleep.assert_any_call(40)
            self.assertEqual(get.call_count,2)

    def test_incorrect_range_fails_immediately(self):
        response = self.response(b'grib')
        response.headers = {'Content-Range':'bytes 0-3/200'}
        with patch.object(m.time,'sleep'), patch.object(m.urllib.request,'urlopen',return_value=response) as get:
            with self.assertRaises(ValueError):
                m.request(self.url,100,4)
            self.assertEqual(get.call_count,1)


class IcelandForecastTests(unittest.TestCase):
    def test_fine_longitude_rounding_keeps_atlantic_edge_in_date_line_crop(self):
        run=datetime(2026,10,21,tzinfo=timezone.utc)
        # A decoded 330-degree point can wrap to -29.999999999999943.
        lat=np.repeat([18.,18.1],3)
        lon=np.tile([170.,170.1,330.00000000000006],2)
        keys={'validityDate':20261021,'validityTime':300,'dataDate':20261021,'dataTime':0,'units':'K','startStep':3,'endStep':3,'packingError':.001}
        with patch.object(m.ec,'codes_new_from_message',return_value=1),patch.object(m.ec,'codes_release'),patch.object(m.ec,'codes_get',side_effect=lambda g,k:keys[k]),patch.object(m.ec,'codes_get_array',side_effect=lambda g,k:lat if k=='latitudes' else lon),patch.object(m.ec,'codes_get_values',return_value=np.full(6,280.)):
            ys,xs,values,*_=m.decode(b'grib',run,3,[-190,18,-30,18.1])
        self.assertEqual(xs[-1],-30.)
        self.assertEqual(xs[0],-190.)
        self.assertEqual(values.shape,(2,3))

    def test_extended_bounds_cover_europe_svalbard_and_northeast_greenland(self):
        west,south,east,north=m.BOUNDS
        self.assertEqual(west,-30)
        for lat,lon in [(78.2,15.6),(82.,-25.),(40.4,-3.7),(41.9,12.5),(55.8,37.6),(30.,31.2)]:
            self.assertTrue(west<=lon<=east and south<=lat<=north)
        self.assertEqual(m.ASSET_VERSION,'euroatlantic-v5')

    def test_ecmwf_fills_the_nordic_domain_when_its_forecast_has_ended(self):
        exclusion=np.ones((16,16),dtype=bool)
        nordic={'images':{'temperature':{'2026-10-07T21:00:00.000Z':'temperature.webp'}}}
        self.assertIs(m.nordic_exclusion_for_time(nordic,'2026-10-07T21:00:00.000Z',exclusion),exclusion)
        self.assertIsNone(m.nordic_exclusion_for_time(nordic,'2026-10-10T21:00:00.000Z',exclusion))

    def test_missing_nordic_dependencies_restore_only_six_referenced_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            paths=['data/forecast-cache/current/temperature.webp',
                   *(f'data/forecast-cache/current/{kind}-legend.webp' for kind in m.FIELDS)]
            manifest={'images':{'temperature':{'now':paths[0]}},
                      'legends':dict(zip(m.FIELDS,paths[1:]))}
            calls=[]
            def restore(selected):
                calls.append(selected)
                for name in selected:
                    path=root/name;path.parent.mkdir(parents=True,exist_ok=True)
                    Image.new('RGBA',(2,2),(0,0,0,255)).save(path,format='WEBP')
            self.assertEqual(m.ensure_nordic_inputs(manifest,root,restore),root/paths[0])
            self.assertEqual(calls,[paths])
            m.ensure_nordic_inputs(manifest,root,restore)
            self.assertEqual(len(calls),1)
            (root/paths[0]).unlink()
            with self.assertRaises(FileNotFoundError):
                m.ensure_nordic_inputs(manifest,root,lambda paths:None)
            manifest['images']['temperature']['now']='../outside.webp'
            with self.assertRaises(ValueError):m.ensure_nordic_inputs(manifest,root,restore)

    def test_numeric_gust_grid_keeps_coordinates_zero_and_native_maximum_interval(self):
        lat=np.array([60.75,61.,61.25,69.,69.25]);lon=np.array([-28.25,-28.,-27.75,-12.,-11.75])
        values=np.arange(25,dtype=float).reshape(5,5);values[1,1]=0
        frames={3:{'lat':lat,'lon':lon,'10fg':values,'gust_start':2,'gust_end':3}}
        grid=m.gust_grid(frames,datetime(2026,10,7,12,tzinfo=timezone.utc))
        self.assertEqual(grid['latitudes'],[61.,61.25,69.]);self.assertEqual(grid['longitudes'],[-28.,-27.75,-12.])
        self.assertEqual(grid['samples'][0]['values'][0],0);self.assertEqual(len(grid['samples'][0]['values']),9)
        self.assertEqual(grid['samples'][0]['start'],'2026-10-07T14:00:00.000Z')
        self.assertEqual(grid['samples'][0]['end'],'2026-10-07T15:00:00.000Z')
    def test_europe_gust_tiles_cover_native_grid_and_preserve_intervals(self):
        lat=np.arange(18,84.01,.25);lon=np.arange(-30,60.01,.25)
        values=np.full((len(lat),len(lon)),12.345);values[0,0]=0
        run=datetime(2026,10,7,18,tzinfo=timezone.utc)
        frames={3:{'lat':lat,'lon':lon,'10fg':values,'gust_start':2,'gust_end':3}}
        manifest=m.europe_gust_manifest('20261007T18Z-euroatlantic-v3')
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);m.write_europe_gusts(frames,run,root)
            self.assertEqual(len(list(root.glob('*.json'))),9)
            for entry in manifest:
                grid=json.loads((root/Path(entry['path']).name).read_text())
                self.assertEqual(grid['region'],'Europe')
                self.assertEqual(grid['bounds'],entry['bounds'])
                self.assertEqual(grid['grid_spacing_degrees'],.25)
                self.assertEqual(len(grid['samples'][0]['values']),len(grid['latitudes'])*len(grid['longitudes']))
                self.assertEqual(grid['samples'][0]['start'],'2026-10-07T20:00:00.000Z')
                self.assertEqual(grid['samples'][0]['end'],'2026-10-07T21:00:00.000Z')
            self.assertEqual(json.loads((root/Path(manifest[0]['path']).name).read_text())['samples'][0]['values'][0],0)
            rome=json.loads((root/Path(manifest[4]['path']).name).read_text())
            self.assertTrue(rome['latitudes'][0]<=41.9<=rome['latitudes'][-1])
            self.assertTrue(rome['longitudes'][0]<=12.5<=rome['longitudes'][-1])

    def test_hourly_wind_interpolates_components_not_speed(self):
        lower={'2t':np.array([[270.]]),'10u':np.array([[4.]]),'10v':np.array([[0.]]),
               'tp':np.array([[.003]]),'tcc':np.array([[.2]])}
        upper={'2t':np.array([[282.]]),'10u':np.array([[-4.]]),'10v':np.array([[0.]]),
               'tp':np.array([[.009]]),'tcc':np.array([[.8]]),'10fg':np.array([[12.]])}
        fields=m.hourly_fields(lower,upper,.5)
        self.assertAlmostEqual(fields['wind'][0,0],0)
        self.assertAlmostEqual(fields['temperature'][0,0],276)
        self.assertAlmostEqual(fields['clouds'][0,0],.5)
        self.assertAlmostEqual(fields['rain'][0,0],2)  # 6 mm over 3 hours, not 6 mm/h.

    def test_decreasing_accumulation_does_not_make_up_rain(self):
        a={k:np.array([[0.]]) for k in ['2t','10u','10v','tp','tcc']}
        b={**a,'tp':np.array([[-.001]]),'10fg':np.array([[5.]])}
        with self.assertRaises(ValueError):m.hourly_fields(a,b,.5)

    def test_both_precipitation_tiers_accept_native_ccsds_precision_but_reject_large_error(self):
        run=datetime(2026,10,21,tzinfo=timezone.utc)
        for spacing,error,accepted in [(.1,2**-13,True),(.25,2**-13,True),(.1,.001,False),(.25,.001,False)]:
            axis=np.array([0.,spacing]);grid=np.zeros((2,2))
            decoded=(axis,axis,grid,'m',0,42,error)
            rows={'tp':{'_offset':0,'_length':4,'_grid_spacing':spacing}}
            with patch.object(m,'request',return_value=b'grib'),patch.object(m,'decode',return_value=decoded):
                if accepted:self.assertEqual(m.read_step(run,42,rows)['tp_packing_error'],error)
                else:
                    with self.assertRaises(ValueError):m.read_step(run,42,rows)

    def test_grib_rounding_decrease_is_zero_within_both_error_bounds(self):
        a={k:np.array([[0.]]) for k in ['2t','10u','10v','tp','tcc']}
        a['tp_packing_error']=2**-18
        b={**a,'tp':np.array([[-1.52587890625e-5]]),'tp_packing_error':2**-17,'10fg':np.array([[5.]])}
        self.assertEqual(m.hourly_fields(a,b,.5)['rain'][0,0],0)
        b['tp']=np.array([[-3e-5]])
        with self.assertRaises(ValueError):m.hourly_fields(a,b,.5)

    def test_render_keeps_mercator_north_at_top_and_rain_transparent(self):
        palette=np.array([[i,i,i,255] for i in range(64)],dtype=np.uint8)
        lat=np.array([61.,69.]);lon=np.array([-28.,-12.])
        grid=np.array([[0.,0.],[30.,30.]])
        with tempfile.TemporaryDirectory() as directory,patch.object(m,'SIZE',16),patch.object(m,'BOUNDS',[-28,61,-12,69]):
            path=Path(directory)/'wind.webp';m.render(grid,lat,lon,'wind',palette,path)
            with Image.open(path) as im:
                self.assertEqual(im.getpixel((0,0))[0],63)
                self.assertEqual(im.getpixel((0,15))[0],0)
            m.render(np.zeros((2,2)),lat,lon,'rain',palette,path)
            with Image.open(path) as im:self.assertEqual(im.getpixel((4,4))[3],0)

    def test_expanded_temperature_range_retains_distinct_extremes_and_zero(self):
        palette=np.array([[i,i,i,255] for i in range(128)],dtype=np.uint8)
        lat=np.array([61.,69.]);lon=np.array([-28.,-12.])
        with tempfile.TemporaryDirectory() as directory:
            for celsius,expected in [(-60,0),(-40,21),(0,64),(30,96),(60,127)]:
                path=Path(directory)/'temperature.webp'
                m.render(np.full((2,2),celsius+273.15),lat,lon,'temperature',palette,path,
                         bounds=[-28,61,-12,69],size=4)
                with Image.open(path) as im:self.assertEqual(im.getpixel((1,1))[0],expected)

    def test_nordic_domain_mask_reprojects_north_and_excludes_only_coverage(self):
        with patch.object(m,'SIZE',5):
            alpha=np.array([[255,255],[0,0]],dtype=np.uint8)
            mask=m.nordic_exclusion(alpha,m.BOUNDS)
            self.assertTrue(mask[0].all())
            self.assertFalse(mask[-1].any())
            east=m.nordic_exclusion(np.full((2,2),255),[30,18,60,84])
            self.assertFalse(east[:,:3].any())
            self.assertTrue(east[:,-1].all())

    def test_all_fields_leave_nordic_pixels_clear_even_when_ecmwf_rains(self):
        palette=np.full((64,4),255,dtype=np.uint8)
        lat=np.array([m.BOUNDS[1],m.BOUNDS[3]]);lon=np.array([m.BOUNDS[0],m.BOUNDS[2]])
        with tempfile.TemporaryDirectory() as directory,patch.object(m,'SIZE',16):
            exclusion=np.zeros((16,16),dtype=bool);exclusion[:,8:]=True
            for kind in m.FIELDS:
                path=Path(directory)/(kind+'.webp')
                value=sum(m.RANGES[kind])/2
                m.render(np.full((2,2),value),lat,lon,kind,palette,path,exclusion)
                with Image.open(path) as im:
                    self.assertEqual(im.getpixel((4,4))[3],255)
                    self.assertEqual(im.getpixel((12,4))[3],0)

if __name__=='__main__':unittest.main()





class SnowRenderingTests(unittest.TestCase):
    def test_categorical_snow_uses_nearest_neighbour_and_does_not_bleed_into_dry_pixels(self):
        lat=np.array([18.,84.]);lon=np.array([-30.,60.]);rate=np.ones((2,2))
        phase=np.array([[1.,5.],[1.,5.]])
        palette=np.array([[0,120,240,255]]*64,dtype=np.uint8)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'rain.webp'
            m.render(rate,lat,lon,'rain',palette,path,size=32,precipitation_type=phase)
            with Image.open(path) as image:
                self.assertEqual(image.getpixel((1,1))[:3],(0,120,240))
                self.assertEqual(image.getpixel((30,1))[:3],(234,94,218))
            m.render(np.zeros((2,2)),lat,lon,'rain',palette,path,size=32,precipitation_type=phase)
            with Image.open(path) as image:self.assertEqual(np.array(image)[:,:,3].max(),0)
